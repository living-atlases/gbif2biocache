# Design: from GBIF Parquet to a biocache index

Date: 2026-12-26

Status: prototype, checked against a local biocache-service 3.8.1 and compared with a production index built by la-pipelines. Not ready to load into a production portal: see "Two things to know before loading into a real portal".

## The question

Can a Living Atlas portal show the records GBIF has already interpreted, without running la-pipelines on them?

biocache-service reads a Solr index, not Parquet. So the answer needs a step that writes that index from the Parquet, and that step has to add the few things a Living Atlas index has and GBIF's export does not.

## What "compatible" means here

A document is compatible when biocache-service answers on it: search, facets, the record page and the map. That Solr accepts the document is necessary and not enough, so both are tested.

The target is fixed by three things, all read from code and not from memory:

1. **The Solr schema** la-docker-compose deploys for biocache-service 3.8.1 and la-pipelines 3.2.22: `livingatlas/solr/conf/managed-schema` of AtlasOfLivingAustralia/pipelines at commit `ede867d7` (sha256 `251d68de…`). It ships in `src/gbif2biocache/data/` and a test checks its hash.
2. **What la-pipelines writes** into each field: `IndexRecordTransform.createIndexRecord` and `convertIndexRecordToSolrDoc`.
3. **What biocache-service names** in its code: `id`, `dataResourceUid`, `taxonConceptID`, `lft` and `rgt`, `names_and_lsid`, `lat_long` and the `point-*` grid fields, `firstLoadedDate` (its default sort), `assertions`.

## The input

GBIF's flat export, format 1.2.0: one folder per dataset and attempt, with `occurrence/` (363 columns in the sample read) and `verbatim/` (198 columns), joined by `gbifID`. The older nested format is refused with a message.

Two facts about the 1.2.0 columns decided the mapping:

- **The taxonomy has one set of columns per checklist.** The unprefixed columns (`taxonKey` like `6GHZK`) are GBIF's match against its default checklist, Catalogue of Life. The `gbif_*` columns are the match against the classic GBIF backbone, with numeric keys. A portal on the GBIF backbone, such as registros.gbif.es, has those numeric keys as its `taxonConceptID`. So the taxonomy is read from one checklist's columns, `gbif_` by default (`--checklist`).
- **`verbatim` is the publisher's record**, term by term, plus an `otherTerms` JSON for terms outside Darwin Core.

## The rules

One record becomes one document, in this order (later steps overwrite earlier ones):

1. **Verbatim terms**, by la-pipelines' rule: a term that has an interpreted value is indexed as `raw_<term>`; any other under its own name; and when the schema has no field of that name, as `dynamicProperties_<term>`. GBIF's internal terms (`http://unknown.org/…`) are left out.
2. **Interpreted columns whose name is a field of the schema** (133 of them): GBIF's value, coerced to the field's type. Not the taxon terms: in `occurrence` they mix the publisher's value with the Catalogue of Life match.
3. **Explicit rules** for what has another name or has to be worked out:

| Fields | From |
|---|---|
| `id` | With `--ids`, the id the record already has in the portal, found by la-pipelines' unique key (see "The ids of the records"). Otherwise, and for a record the portal does not have, a version 5 UUID of `https://www.gbif.org/occurrence/<gbifID>`: the same record always gets the same id, and anyone can work it out. `--id gbifid` uses the gbifID itself. The gbifID is also kept in `dynamicProperties_gbifID`. |
| `eventDate` | `eventDateGte`, only when the date names its day. GBIF gives a year or a month its first instant; la-pipelines leaves the date empty and keeps `year` and `month`. |
| `eventDateEnd` | The end of the interval in `eventDate` (`2020-06-30/2020-07-13`), at the start of that day, only when the record gives a range. |
| `decade`, `occurrenceYear` | `year`. `occurrenceYear` is the first instant of the year in the zone of `--time-zone`; for a year before that zone had a standard time (1901 in Madrid) la-pipelines writes it with the zone's standard time of today, and so does this. |
| `country` | `countryCode`, with GBIF's country names; for `ZZ`, GBIF's code for a country it could not read ("Yugoslavia", "Africa"), `unknown or invalid`, the title gbif-api gives it and la-pipelines writes |
| `lat_long`, `point-1` … `point-0.0001`, `point-0.02`, `geodeticDatum` | The coordinates, rounded as Java's `DecimalFormat` with HALF_UP does. `tests/data/java-points.tsv` holds values written by Java itself. |
| `spatiallyValid` | not GBIF's `hasGeospatialIssues`; with `--geocode`, no issue among those GBIF calls geospatial (a coordinate out of range, a country that is not the coordinates', a presumed sign or swap) |
| `taxonConceptID`, `scientificName`, `taxonRank`, `taxonRankID`, `kingdom` … `species` and their `…ID`, `subspecies`, `names_and_lsid`, `common_name_and_lsid` | The checklist's columns, or the names index (below) |
| `sex`, `typeStatus` | The published term, read as the la-pipelines the node runs reads it (2.19, with gbif-parsers 0.63: `SexParser`, `TypeStatusParser` and their lists of names, copied here), not GBIF's vocabulary concept. That reader takes letters and the two signs alone, so `, Macho` and `2♂` are `MALE`, and `, Hembra, Hembra` is nothing because the list has no such name; a type status of `P` is nothing and `TYPE_STATUS_INVALID`, where GBIF reads a paratype. `--sex gbif` and `--type-status gbif` keep GBIF's reading (`INDETERMINATE` and `MIXED` too). | Checked on the whole index: see "A run of the whole index". |
| `lifeStage`, `occurrenceStatus` | GBIF's vocabulary concept, written as the portal's index holds it: `PRESENT`, and for `lifeStage` the text la-pipelines writes, `{"concept": "Adult", "lineage": ["Adult"]}`. That text is what the portal's facet shows today; it is copied so that a resource loaded with this tool and one loaded with la-pipelines fall under the same facet value. | `occurrenceStatus` was checked on a load of November 2026; `lifeStage` on loads of September 2025, the most recent that have it. |
| `establishmentMeans`, `degreeOfEstablishment`, `pathway` | GBIF's concept with a capital first letter (`Native`, `WidespreadInvasive`): the node's la-pipelines reads them with the vocabulary files it keeps, which are of 2022 and name the concepts so; GBIF names them `native` since. `--concept-names gbif` leaves GBIF's. | 11.4 million records of the node have one. |
| `assertions`, `geospatialIssues`, `taxonomicIssues`, `datePrecision`, `coordinateUncertaintyInMeters` | la-pipelines' own interpretation on top of GBIF's (`ala.py`, below) |
| `dataResourceUid`, its name, provider, the uids of its hubs (la-pipelines does not index their names), `contentTypes`, `provenance` | The attribution map, which `gbif2biocache attribution` writes from the collectory's data resources |
| Default values | The Darwin Core values the collectory holds for a data resource (`defaultValues` in the attribution map) are given to a record that lacks the term, before anything else reads it, as la-pipelines does. `defaultValuesUsed` says the data resource has such values, not that one was used. |
| `collectionUid`, `institutionUid` and their names | With `--collectory`: the collection the collectory maps the record's `institutionCode` and `collectionCode` to, and that collection's institution, as la-pipelines does. The institution linked to the data resource is not used. |
| `license` | The licence the record was published with, by the name la-pipelines gives it (`CC-BY-NC 4.0 (Int)`; its list of patterns is copied here); for a record without one, the collectory's licence type (`CC-BY-NC`); without an attribution map, GBIF's. |
| `dynamicProperties_gbifDatasetKey` | The GBIF dataset the record comes from. A data resource can hold many datasets, and a load replaces one of them by this key. |
| `dynamicProperties_gbifAttempt`, `dynamicProperties_gbifSuccessAt` | The attempt of the export the record was converted from, and when GBIF wrote that attempt's `_SUCCESS` in the bucket. `fetch` notes both in `_fetched.json` next to the export; without that file the attempt is the folder's name and the time is left out. GBIF writes `_SUCCESS` again when it reprocesses an attempt in place, so a newer `_SUCCESS` in the bucket than in the index means the records are out of date even with the same attempt. |
| `firstLoadedDate`, `lastProcessedDate`, `lastLoadDate` | When GBIF first saw the record, when GBIF interpreted it, when the conversion ran |

4. **la-pipelines' own checks** (`ala.py`), read from its interpreters and written the same way:
   - *Which of GBIF's issues are kept.* la-pipelines keeps the issues of its temporal, location, basic and multimedia records; GBIF's taxon, institution and collection issues never reach the index, and the continent ones are la-pipelines' own (below). `assertions` is those plus la-pipelines' taxon issues; `geospatialIssues` is the location ones; `taxonomicIssues` is, by a slip in la-pipelines that is copied here, the *temporal* ones, and only when the taxon has an issue.
   - *Dates:* `MISSING_COLLECTION_DATE`, `FIRST_OF_MONTH`, `FIRST_OF_YEAR`, `FIRST_OF_CENTURY`, `ID_PRE_OCCURRENCE`, `GEOREFERENCE_POST_OCCURRENCE`, and `datePrecision` (`DAY`, `MONTH`, `YEAR`, the three `…_RANGE`, `NOT_SUPPLIED`).
   - *Location:* `MISSING_GEODETICDATUM`, `LOCATION_NOT_SUPPLIED`, the five `MISSING_GEOREFERENCE…`, `GEOREFERENCED_DATE_UNLIKELY`, and the uncertainty rule: a record without one gets `COORDINATE_UNCERTAINTY_METERS_INVALID`; when `coordinatePrecision` is a distance over a metre, it is taken as the uncertainty, with `UNCERTAINTY_IN_PRECISION`.
   - *Taxon:* with `--match-by verbatim` the names service is asked as la-pipelines asks it (the published classification, name, rank, authorship and the data resource's hints), and its answer gives the taxon, `matchType`, `nameType`, the species groups and the issues (`TAXON_MATCH_FUZZY`, `TAXON_MATCH_HIGHERRANK`, `TAXON_HOMONYM`…, `MISSING_TAXONRANK`, `NAME_NOT_SUPPLIED`, `UNKNOWN_KINGDOM`, `INVALID_SCIENTIFIC_NAME`).
   - *Continent* (`ala.continent`, la-pipelines' `ContinentParser` branch by branch): la-pipelines gives that code the portal's own layers, which name no continent, so every point is "in the ocean" to it. A record with coordinates has no continent, and the one it was published with gives `CONTINENT_COORDINATE_MISMATCH` (41.6 million records of the node); a published text that is no continent gives `CONTINENT_INVALID`. A record without coordinates keeps the published continent, or gets the one of its country when the country is in one continent only (`CONTINENT_DERIVED_FROM_COUNTRY`; not Spain, which is in two). GBIF's own continent, which also comes from the point, is not used, unless the portal asks for it with `--continent gbif`: then every record has GBIF's continent and GBIF's issues for it, and the index differs on purpose from one la-pipelines built (41.6 million records of the node would get a continent).
   - *Dates read day first* (`ala.day_first`): a `modified`, `dateIdentified` or `eventDate` of numbers that GBIF flagged as invalid and la-pipelines reads day first: "8/4/2021", "08-04-2021", "8.4.2021", and with a time, "1/9/2011 10:00:00". For `eventDate`, only when the record has no day, month and year columns, or when they give the same day (then only the issue goes). Left as GBIF left them: a year of two digits, "ddMMyyyy", a time zone, an hour of one digit (la-pipelines does not read that one either), and a text whose day-first reading contradicts the columns.
   - *Columns that make no date* (`ala.columns_read`): la-pipelines 2.19 makes no date of the published `year`, `month` and `day` when the day is 0, when the year, the month and the day are all 0, when the month does not have that day (the 31st of November), when there is a month or a day and no year, or a day and no month. GBIF now takes what it can of them (October 1982 from 1982, 10, 0). There the date is the one of `eventDate` when that is a plain `2001-08-01`, `2001-08` or `2001`, and otherwise none; the record has `RECORDED_DATE_INVALID`, and `RECORDED_DATE_MISMATCH` too when neither the columns nor a published `eventDate` gave a date (`-0-0`, `1900-01-00`). A month out of 1 to 12 is left as GBIF has it: production has the year of 1884, 18. Read from the bytecode of `MultiinputTemporalParser.parseRecordedDate` and `ThreeTenNumericalDateParser.parse` in the jar the node runs.
   - *A text and columns that disagree:* when `eventDate`, read day first, is another day than `year`, `month` and `day` give ("09/08/1984" beside 1984, 06, 09), la-pipelines keeps what the two share (the year, or the year and the month) and gives `RECORDED_DATE_MISMATCH`, not GBIF's `RECORDED_DATE_INVALID`. Checked on the year alone; the year and the month are in a unit test only.
   - *A day of the year written as a date:* GBIF reads `startDayOfYear` and `endDayOfYear`, and gives `RECORDED_DATE_INVALID` when one holds a date ("2015-09-01"). la-pipelines 2.19 reads neither, so the issue is dropped when the `eventDate` is a plain date or a range of two and the columns, if any, make a date.
   - *Two dates compared* (`ID_PRE_OCCURRENCE`, `GEOREFERENCE_POST_OCCURRENCE`): a date of a year or a month alone counts from its first day, so a record collected on 2013-04-19 and identified in "2013" was identified before it was collected. `georeferencedDate` is the published text, read day first too ("13/11/2023").
   - *Time zone:* la-pipelines reads a date that names no zone in the zone of the machine it runs on. `--time-zone Europe/Madrid` does the same for `eventDate`, `eventDateEnd` and `occurrenceYear`.
   - *The place, with `--geocode`* (`geocode.py`): la-pipelines does not take the country and the province from GBIF, it looks the coordinates up in shapefiles the portal chooses. The same layers are asked the same questions here. The country of the point is the country layer's, else the sea layer's, else what the four corners of a square around the point agree on. The country the record names is compared with it by GBIF's rule, which also tries the point with a sign changed or the coordinates swapped (`PRESUMED_NEGATED_LONGITUDE`…, `COUNTRY_COORDINATE_MISMATCH`, `COUNTRY_DERIVED_FROM_COORDINATES`); la-pipelines flags such a point and leaves it where it was, where GBIF moves it. `stateProvince` is the province layer's value, else the published one, and in both cases only if the portal's list of province names has it. `biome` is the pixel of the biome bitmap. Then `STATE_COORDINATE_MISMATCH`, `COORDINATES_CENTRE_OF_STATEPROVINCE` and `COORDINATES_CENTRE_OF_COUNTRY`. GBIF's own verdict on the country is dropped. Without `--geocode`, the country and its issues are GBIF's and there is no `biome`.
5. **Counts in Solr.** `assertionsCount`, `geospatialIssuesCount`, `imageIDsCount` and the other counts are not sent: la-pipelines' Solr configuration has an update chain that counts the values of those fields, and the configset here has the same chain.
6. **The portal's spatial layers, with `--sampling`** (`sampling.py`): the value of each enabled layer of the portal's spatial service at the record's point, one field per layer (`cl…` a named area, `el…` a number). The same three calls la-pipelines' sampling makes: the list of layers, a job with the different points (25,000 per job), and the file the job leaves.
7. **The portal's species lists, with `--lists`** (`lists.py`): the authoritative lists of the portal's lists tool. A record whose taxon is an item of a list gets `speciesListUid`, and `countryConservation`, `stateConservation`, `countryInvasive` or `stateInvasive` when the list's region is the record's country or province. The taxon is matched by its id alone, as in la-pipelines: a subspecies of a listed species is not in the list.
8. **Outliers, with `--no-outlier-layers`:** a portal that has no expert distributions and runs no jackknife has `outlierLayerCount` 0 and `distanceFromExpertDistribution` -1 in every record (the node: all 62.2 million). The option writes those two. A portal that has such layers needs la-pipelines' outlier steps, which are not here.
9. **Sensitive species, with `--sensitive`** (`sensitive.py`): the portal's sensitive data service says which species are sensitive, and what applies to a record of one of them in its country and province. The same three calls la-pipelines makes: the portal's rules (`api/generalisations`), whether a species is sensitive at all (`api/isSensitive`, once per taxon) and, for the records of those species only, the lists that apply (`api/report`). The rules are then applied here, as la-pipelines applies them on its own machines with the classes of the service's client, which `sensitive.py` ports line by line:
   - *The point* is moved to a grid of the size the list asks for (10 km in the node: a tenth of a degree) and everything worked out from a point is worked out from the new one: `lat_long`, the `point-*` grid fields and the sampled layers. The country, the province and the issues stay those of the true point, as in la-pipelines.
   - *Cleared:* what the portal's rules clear (in the node: the locality, the verbatim coordinates, the footprint, the location remarks and the event id), both the interpreted value and the published one.
   - *Written:* `sensitive` (`generalised`, or `alreadyGeneralised` when the record was published with a note in `dataGeneralizations` or `informationWithheld`, or its point did not move), `dataGeneralizations` (the portal's sentence, after the published note if there was one), `generalisationInMetres`, `generalisationToApplyInMetres`, and an uncertainty of the size of the grid.
   - *The values before* go to `sensitive_<term>`, which biocache-service shows only to who may see them.
   - *Copied as they are:* the uncertainty is not added to the published one unless that is a whole number in the published text with no interpreted value (Java cannot read `250.0` as a whole number, and starts from 0); `generalisationToApplyInMetres` is a copy of `generalisationInMetres`; the published `decimalLatitude` (`raw_decimalLatitude`) is replaced by the generalised one.
   - *Stops the conversion:* a service that does not answer, an answer that is not what was asked, a kind of rule not known here, and a rule that changes an interpreted value other than the coordinates, the uncertainty, the locality and the footprint (a portal that hides the date or the name of the taxon: not written). A record whose species could not be checked is never indexed as if it were not sensitive.
   - `--sensitive-cache FILE` keeps the answers between runs. An old answer can say a species is not sensitive when the portal has since listed it: the file has to go when the portal's lists change. The rules are asked again in every run.
   - `load` into a Solr on another machine refuses to start without `--sensitive`, unless `--without-sensitive` says the portal protects no species.
10. **Duplicates, with `cluster` and `--clusters`** (`cluster.py`): la-pipelines' clustering, which reads the finished documents of every data resource at once. So it is a step of its own, after the conversion: `convert --out` writes the documents of each resource to a file, `cluster` reads all the files and writes which records are duplicates of which, and `send --clusters` (or `load --clusters`) adds that to the documents on their way to Solr.
   - *Candidates:* records that share a key. Every record with a species has the key of its species, point to a thousandth of a degree and day; a specimen has one more per identifier (`occurrenceID`, catalogue number and others, without punctuation); then the taxon with the type status, and the taxon with the year and the collector. A group of 50 candidates or more is not compared at all (la-pipelines' `candidatesCutoff`, which the node leaves at its default).
   - *Compared two by two* with the rules of GBIF's `clustering-gbif` 1.0.9, the library la-pipelines calls. Its source is not published where it was looked for, so the rules were read from the jar la-pipelines uses, decompiled.
   - *The representative* of a pair is the record with more decimals in its coordinates, then the more complete date, then the lowest id; the other is the duplicate. A duplicate found with several representatives keeps one. Written: `isInCluster`, `duplicateStatus` (`REPRESENTATIVE` or `ASSOCIATED`), `duplicateType` (`SAME_DATASET` or `DIFFERENT_DATASET`), `isDuplicateOf`, `isRepresentativeOf`, `associatedOccurrences` and `duplicateJustification`.
   - *Copied as they are:* la-pipelines looks for the date of each candidate where its index records do not keep it, so every candidate has an empty date and **every pair has "the same date"**: in production two candidates of the same species within 200 metres are duplicates, whatever their days (13,926,373 records have a justification, and all of them say `SAME_DATE`; none says a date is near, different or missing). It gives no institution or collection code either, so no pair is found by those; the collector is the published text, whole; and a sensitive record is compared at its generalised point.
   - *Cannot be copied:* which representative a duplicate keeps when it has several, and the order of the candidates of a group, depend in la-pipelines on how Spark split the work that day. Here the candidates go by id and a duplicate keeps the representative with the lowest id, so two runs give the same result. No rule was found in production's choice: of the 2,685 duplicates of dr320 that have two or three possible representatives inside the resource, production kept the one with the lowest id in 1,261 and the highest in 1,402; the first one found, going through the keys in order, in 1,368 and the last in 1,295.
   - *The dataset of a record* is its data resource, as in la-pipelines: two GBIF datasets loaded into one data resource are `SAME_DATASET`.
11. **Images, with `--images`** (`images.py`): which of the media a record was published with the portal's image-service already holds, and under which id. la-pipelines' image sync does not look at the files: it downloads the service's list for the data resource (`ws/exportDataset/<uid>`: the id of each file and the address it was loaded from) and joins it with the record's media by that address. The same is done here, and the record gets `imageID`, `imageIDs`, `soundIDs`, `videoIDs`, `multimedia` and `multimediaLicense`.
   - It only reads. Sending new files to the image-service is another step of la-pipelines and is not here: a medium the service does not hold yet gives the record nothing.
   - It needs the export in the pipelines layout: the other one has no media.
   - *Copied as they are:* `imageID` is the id of the record's first medium, whatever its kind; an address that several media share gives its image to one of them only; `multimedia` and `multimediaLicense` come in the order of a Java set; an image that two addresses of one record lead to is in `imageIDs` twice.
   - *Cannot be copied:* the order of a record's media and which record keeps a shared address are whatever Spark gave that day. Here: the published order, and the first record read.
12. **Annotations by users are not a step of the conversion.** `userAssertions`, `hasUserAssertions` and `userVerified` are written into the index by biocache-service itself, from its own store, when a user annotates a record; its `/sync` writes them all again into a new index (read in biocache-service's `AssertionService`; la-pipelines has no code for them). A collection built here needs that call once it is in service, as one built by la-pipelines does. The node has 15 such records. la-pipelines' `AnnotationPipeline` is another thing (datasets of annotations, `annotationsUid`), which no record of the node has.


Every value is checked against the schema before it is sent. A value the schema has no field for is dropped and named in the report, so nothing disappears in silence. `gbif2biocache columns` shows the fate of every column before converting.

### The three things GBIF cannot give

- **The data resource.** A record without `dataResourceUid` is not indexed, in la-pipelines too. It comes from a map of GBIF dataset key to data resource that the operator provides. `gbif2biocache attribution` writes that map from the collectory.
- **The record id.** The one the portal already gave the record, with `--ids`; else derived from the gbifID, as above.
- **The portal's taxonomy.** Two cases:
  - A portal on the GBIF backbone: the checklist's keys are already its concept ids. What is missing is `lft` and `rgt` (which biocache-service uses to find a taxon with everything under it), species groups and vernacular names. `--namematching URL` asks the portal's ala-namematching-service for them, once per distinct taxon. That service can be a local one on a copy of the portal's name index (see "Names index" below).
  - A portal with its own taxonomy: `--namematching URL --match-by name` matches by name and classification, and the ids are the portal's.

## What has been checked

| Check | Result | How to repeat it |
|---|---|---|
| Unit tests of every module | 90 pass | `.venv/bin/pytest` |
| Solr 8.9 with the biocache configset accepts the documents and answers text, date, facet, sort and spatial queries; a load Solr refuses is rolled back | 17 tests pass | `scripts/solr-up.sh`, then `pytest` |
| biocache-service 3.8.1 on that index: search, facets, filters by polygon and radius, the record page and a map tile | 12 tests pass | `scripts/e2e-up.sh`, then `pytest` |
| A real dataset (4,866 records, cetaceans and sea turtles off southern Spain) loads and is served | 4,866 found, 133 fields, 0 values dropped, 8 seconds (about 600 records a second) | the commands in the README |
| Two real datasets compared record by record with registros.gbif.es, whose index la-pipelines built | below | `gbif2biocache parity … --ws https://registros-ws.gbif.es --fq dataResourceUid:dr603 --their-time-zone Europe/Madrid` |

### Compared with a production index

registros.gbif.es has a data resource (dr603) of records repatriated from GBIF, which keeps each record's gbifID. Fourteen datasets of the bucket are in it; two were compared, on up to 46 fields per record. Records are read in gbifID order, so the same command compares the same records again.

| | Dataset 1: cetaceans and turtles (`9b73aa44`, 4,866 records) | Dataset 2: citizen science, marine (`aa0eee05`, 9,831 records) |
|---|---|---|
| Records looked up | the first 302 | every 20th: 458 |
| Found and compared | 300 | 400 |
| Generalised as sensitive on the portal, set apart | 0 | 18 |
| Not found on the portal | 2 | 40 |
| Coordinates, the five grid fields, country, year, month, `eventDate`, basis of record, `spatiallyValid` | equal in all 300 | equal in all 400 |
| Taxonomy (name, concept id, rank, the seven ranks, `names_and_lsid`) | equal in all 300 | equal in 388; in the other 12 (3 %) the portal has another taxon |
| Fields equal in every record | 32 of 44 | 21 of 44 |
| Differences without an explanation | none | none |

The 210 records of dataset 2 that are not of species rank (genera, families, 12 subspecies) were compared too: 205 found, the taxon equal in 201, and `subspecies` equal in the 10 that have it on both sides.

What the differences are:

| Field | Difference | Reason, and how sure |
|---|---|---|
| The taxon, in 17 of 642 records of dataset 2 | *Ichthyaetus audouinii* here, *Larus audouinii* there; *Macropodia* here, *incertae sedis* there | All 17 classified against the `idmap.txt` of the index of 2023. In 14 the portal holds a synonym of the taxon this tool has (2481193 *Larus audouinii*, synonym of 7406504 *Ichthyaetus audouinii*) and has no `left` and `right` for the record, so a search for the accepted taxon and everything under it misses it there. In 3 the portal has *incertae sedis* for a genus GBIF matched. Why the portal kept the synonym is not known: a local names server on that same index answers the accepted taxon for that name. An earlier version of this page blamed an older copy of the backbone; that was wrong. |
| Coordinates and dates of 18 records of dataset 2 | Exact here; rounded to 0.1 degrees and without month there | The portal generalises sensitive species. Checked: those records have `sensitive: generalised` there. **This tool did not do it then**; it does with `--sensitive` (rule 9). |
| `eventDate` | Two hours apart | la-pipelines reads a date without a time zone in the zone of the machine it runs on. Checked: with `--their-time-zone Europe/Madrid` all 905 dates compared agree; without it none does. |
| `left`, `right`, `speciesGroups` | Missing without `--namematching`; equal with it | With a local names server on the portal's index and its species group files: equal in the 400 records of dataset 1 and in the 381 of dataset 2 that have the same taxon. See "Names index". |
| `institutionUid`, `collectionUid`, `dataProviderUid` | Missing here | They come from the collectory. Added later, and equal in the comparison below. |
| `assertions` | Different lists | la-pipelines adds its own checks (`MISSING_GEODETICDATUM` and others) to GBIF's issues. Seen in every record. |
| `spatiallyValid`, 1 record of the 205 not of species rank | `true` here, `false` there | Same cause: the portal's record has `PRESUMED_NEGATED_LONGITUDE`, a check of la-pipelines. |
| `license` | Equal in dataset 1 since the licence rule; `CC-BY-NC` here and `CC-BY-NC 4.0 (Int)` there in dataset 2 | la-pipelines names the licence the record was published with, and falls back on the collectory's licence type. Dataset 2 has no licence per record in GBIF, and the archive the portal loaded has one. |
| `stateProvince` | GBIF's value here, the portal's or none there | la-pipelines sets it from the portal's layers. Probable; not checked. |
| `raw_institutionCode`, `raw_collectionCode`, `raw_catalogNumber` | The publisher's values here; `GBIF.ES`, `GBIF-REPATRIADOS` and the publisher's occurrenceID there | Those two codes are the default values of that data resource in the collectory. la-pipelines only gives a default to a record that lacks the term, so the archive the portal loads for it probably does not carry the publisher's codes. This is inferred from the result: how that archive is built was not read. |
| `collectionUid`, `institutionUid` | None here; one collection and one institution for all 22.5 million records there | They follow from the codes: the portal's are mapped to a collection, and the publisher's (`Alnilam` / `429`, `ICM-CSIC` / `Mediterranean Fishes`) to none. Whether this tool should force the resource's codes on such records is an open decision. |
| `raw_scientificName`, `raw_countryCode` | Without and with authorship; missing here | Probably because that data resource was loaded from a GBIF download, where the "raw" values are already GBIF's. Here they are the publisher's. Not checked. |

The portal also returns `austConservation`, `countryConservation` and names of the collectory's entities, which this tool does not write.

#### A data resource of the node's own

dr1278 (`73319645`, 1,006,768 records, insects) was loaded by la-pipelines from the publisher's archive, so its records have no gbifID: they were matched by `occurrenceID` (`parity --key occurrenceid`). 400 records of the first 60,000 in file order were looked up, and all 400 were found.

- **Equal in all 400:** the taxonomy (name, rank, classification and their ids), `left`, `right`, `speciesGroups`, the five grid fields, `year`, `basisOfRecord` and the publisher's codes.
- **Different for the same reasons as in dr603:** `assertions`, `spatiallyValid` (2) and `stateProvince`.
- **`license`, `dataProviderUid`, `institutionUid` and `collectionUid` were missing or different, and are equal in all 400 since the collectory is asked** (`--collectory`): the provider from the data resource, the collection and institution from the record's codes, and the licence by la-pipelines' rule. The names of those entities are written too; the search answer of the portal gives them under other keys and they were not compared.
- **Coordinates, 2 records:** `41.692526` here and `41.6925` there. The portal's own raw value is `41.6925`, loaded on 2024-11-21; GBIF's verbatim value is `41.6925258` today. The publisher changed the data since the portal loaded it. The 12 differences in `raw_scientificName` and the one in the country are the same kind.
- **`eventDate` was a rule this tool had wrong**, and this comparison found it: the dates of those 400 records are a year alone, the portal has no `eventDate` for them and this tool wrote the 1st of January. Fixed (see the rules). Checked afterwards on 300 records taken at random from the whole dataset, all found: of the 144 with a day, 143 have the same instant when read in the portal's time zone and 1 has no date on the portal; the 69 with a year or a month alone, and the 87 with no date, have none there either. In production, `eventDateEnd` exists for 717,218 of the 62.2 million records, all of them ranges, at the start of the last day.
- **Not run on real records:** a range. This dataset has none. The largest case in the portal is one data resource with 470,251 records dated `2021-04-01/2021-04-30`: the portal gives them both dates, and GBIF's API returns that interval as published, so the rule here gives the same two. Its Parquet was not converted.
- GBIF writes `UNSUPPORTED` as the licence of every record of this dataset (the publisher's is a URL GBIF does not know). It is not a licence, and it is now left out as `UNSPECIFIED` was.

The whole dataset was then loaded again into the local Solr with these rules (1,326 s, convert and load, one process): 1,006,768 documents, none without a matched taxon, all with the collection and the licence name production has; 466,395 with `eventDate` (464,812 in production, whose copy of the data is older) and none with `eventDateEnd` (none in production).

The attribution map of the whole collectory (`gbif2biocache attribution`, 665 requests, 72 s): 572 data resources have a GBIF dataset key. 88 have none, and 4 share their key with another data resource; none of those 8 has records in production.

#### The baseline: a data resource la-pipelines loaded in November 2026

The production index is not uniform: each data resource carries the rules of the la-pipelines version that loaded it. The two comparisons above mix rule differences with data that changed since. So the yardstick is a resource loaded recently whose published values are the same on both sides: dr320 (`858528da`, lichens, 50,066 records, loaded in production on 2026-11-13). `gbif2biocache compare` takes 300 of its records by id, in slices of the id space, and compares every field the portal returns (`fl=*`), without a list of expected fields.

Loaded with `--collectory https://colecciones.gbif.es/ws --namematching https://name-matching.gbif.es --match-by verbatim --time-zone Europe/Madrid --ids <the portal's ids>`:

The comparison was then run over every record of the resource, not a sample (`--sample 60000`): all 50,066 found.

- **199 fields are equal in all 50,066 records** (loaded again with every option of today and its duplicates), the id, the 55 sampled layers and the two outlier fields among them.
- **Different: the duplicate fields, and only they**, in the records below. The duplicates were looked for among the records of this resource alone, and production looks among its 62 million:
  - *Production has 17,646 relations* (a duplicate and its representative) whose duplicate is in dr320. In 219 the representative is in another resource: they cannot be found without the whole collection. In the other **17,427, the two records are candidates here too and the pair gets the same reasons**, every one. In 16,003 the duplicate keeps that same representative here; in 1,424 it keeps another of its possible ones (see rule 10: la-pipelines' choice is not repeatable).
  - *Which records are duplicates* is the same on both sides but for those 219: `isDuplicateOf` is in no record here that lacks it there, and the 124 records that have it only there are duplicates of records of other resources.
  - *In a cluster:* 23,775 records there, 23,623 here. 179 only there: 145 whose every partner is in another resource, and 34 representatives whose duplicate kept another representative here. 27 only here: the other side of those same choices.
- **Only here, 2 fields:** `dynamicProperties_gbifDatasetKey` and `dynamicProperties_gbifID`, on purpose.

Three small resources loaded the same day, whose taxa are in the node's lists, were compared the same way, every record of each (every option on, `--lists https://listas.gbif.es`):

| Resource | Records | Result |
|---|---|---|
| dr956 (`0698948f`) | 566, 491 in a list | All 566 compared: no field different and none missing; 106 equal. |
| dr1122 (`1dbbc24c`) | 68, 34 in a list | All 68 compared: 165 fields equal; only the duplicate fields differed (16 records). With its duplicates (`cluster`, then `send --clusters`): no field different and none missing, 174 equal. The 16 records in a cluster are 8 pairs inside the resource. |
| dr1373 (`9dc1b0df`) | 62, 1 in a list | All 62 compared: 106 fields equal; `modified` differs in all (the publisher changed the records after the portal loaded them). Its one sensitive record had in production `sensitive`, `dataGeneralizations`, `generalisationInMetres`, `generalisationToApplyInMetres` and an uncertainty of 10 km, and nothing of that here. Loaded again with `--sensitive https://datos-sensibles.gbif.es`: those five are equal too (111 fields equal, `modified` the only difference). That record has no coordinates, so it does not check the generalised point. |

**The generalised point** was checked on a fifth resource, dr1368 (`cd0479f6`, a census of forest raptors: 1,088 records, 136 of them of a sensitive species, all with coordinates). Its export in GBIF's bucket was converted with the sensitive step, the service's answer for that species replayed, and the 136 documents compared with what production shows for them (one search). Equal in all 136: `decimalLatitude`, `decimalLongitude` (132 of the points moved), `lat_long` and the six `point-*` fields, the uncertainty, `sensitive`, the two `generalisation…` fields, `raw_decimalLatitude`, `raw_decimalLongitude`, `raw_coordinateUncertaintyInMeters`, and the absence of the cleared fields. Different in all 136: the sentence of `dataGeneralizations` (see "Not checked"). Not part of this check, because the resource was not loaded: its ids, the names service's taxonomy and the sampled layers at the generalised points.

**dr1368 was then loaded whole**, with every option and its duplicates, and all its 1,088 records compared: 170 fields equal in every record, the 55 layers sampled at the generalised points among them. What differs:
- *The names service has changed since production processed the resource* (2026-09-30): it now gives a vernacular name (`vernacularName`, and so `namesLsid` and `common_name_and_lsid`, in all 1,088) and other species subgroups (`Falcons` where production has `Chordata`, `Accipitriformes`, `Aves`). The records production processed since November have the new values: of the 134,130 records of the booted eagle, the 7 with a vernacular name are the 7 processed since then.
- *`sex` in 16 records:* published as "Machos y hembras", which GBIF reads as `MIXED` and la-pipelines does not read. It was a difference then; `sex` is now read with la-pipelines' own reader (rule 3), which reads nothing there either.
- The sentence of `dataGeneralizations` (136) and a few duplicates whose partner is in another resource.

**Records the publisher had already generalised** were checked on dr650 (`765770cf`, 55,909 records, a natural park's database: its records say `UTM1X1` or `UTM10x10` in `dataGeneralizations`). Loaded whole, and all its 55,909 records compared. In the 98 sensitive records both sides have, `sensitive` is `alreadyGeneralised` and the uncertainty and the two `generalisation…` fields are equal; the coordinates are moved all the same, as in production. This resource is no yardstick for the rest: 64 records have their day and month in GBIF's copy and only the year in the node's, and production processed it in September, so 694 records have another taxon today (and with it other names, groups and match issues) and most have the new vernacular names and subgroups. Every difference seen is one of those, a duplicate, or one of the two sensitive species below; the 201 records generalised only here also become duplicates of each other, because they now share a point. It showed three things:
- *What the sensitive data service says changes with the names index.* The node's list of endangered species has an item that the lists tool resolved to a common species of the same genus. The service says today that every record of the common one is sensitive: 200 of this resource are generalised here and not in production, where only some of the records of that species are. The other way round, 2 records of a fern are sensitive in production and not here: today's names index reads that name as a synonym of a species that is not in the list. Neither is a rule of this tool or of la-pipelines; both would happen in production at the next processing.
- *Two rules that were wrong here, fixed:* a taxon that two items of a species list resolve to has that list twice in `speciesListUid` (104 records); and `lifeStage` is read only from the term of that name (GBIF also found a "larva" in the `dynamicProperties` of 45 records).
- *One field that la-pipelines never writes, removed:* `lifeStageLineage` (no record of the node has it; the lineage is inside `lifeStage`).

dr956 also showed a difference of a quarter of an hour in `occurrenceYear` for a record of 1877 (see the rules), now gone.

The names service has to be the portal's own. With a local server on the backbone index of 2024-10 the classification, `left` and `right` were equal, but 9 of 300 records had another `matchType` and all 300 another `speciesSubgroup`; with a local index dated as the one the node's inventory names (2026-07-23) the taxon ids themselves differ. The node's service answers at `https://name-matching.gbif.es`; converting the 50,066 records against it took 6 min 43 s, against 1 min 13 s with a local one.

#### The place: what the node's layers give

Before `--geocode`, one check differed over the whole resource: `PRESUMED_NEGATED_LONGITUDE`, 434 records in production and none here, with no `stateProvince` or `biome` here. All three come from the node's layers, found in the inventory la-toolkit keeps of the node (country `political`, province `provincias` by its field `nameunit`, biome `gadm0`, and the node's list of province names and centre points). With them (`testdata/geocode-gbifes.json`, not in the repository) the three are equal over the 50,066 records. What they showed about the production index:

- **The 434 are Spanish records by the French border.** The country layer is coarse: it puts `42.40, 2.08` in France. With the sign of the longitude changed the point is in Spain, so la-pipelines presumes the sign is wrong and marks the record as not spatially valid. The coordinates are right.
- **Most provinces are missing from the index.** The province layer answers `Barcelona`, `Girona` or `Lleida` for most of these records, but the node's list of province names has no line for them, and a name outside the list is dropped. Of the 50,066 records, all with coordinates in Catalonia, 15,262 have a province (`Tarragona`), 6 `Huesca`, and 34,798 none. Over the whole index: 43.7 of the 62.2 million records have no `stateProvince`, and 38.4 million of those do have a province in the sampled layer of provinces (`cl2`: Barcelona 3.0 million, Cádiz 2.5, València 2.3, Málaga 2.3, Girona 2.1…). The names that are lost are the ones the list lacks (`Barcelona`, `Sevilla`, `Zaragoza`, `Toledo`…) or has without the accent or the second language the layer writes (`Cádiz`, `València/Valencia`, `A Coruña`).
- **Such a record that publishes its province is also flagged.** la-pipelines compares the published province with the one it kept, which is none, so the record gets `STATE_COORDINATE_MISMATCH` ("coordinates don't match supplied state"). In the resources loaded since June 2025, all 165,563 records with coordinates, a published province and no `stateProvince` have it.

All three are copied here, because the aim is the index of today. They are things to fix in the node: a finer country layer, and the lines `stateProvinces.tsv` lacks. After that, this tool follows by changing its configuration, not its code.

Not checked on real records, because the four resources compared have none: a record that names another province than its coordinates' (the rule was only seen in production's counts), a point at sea or abroad, a point that is the centre of its province or country, a record with a datum other than WGS84, a point GBIF moved for a presumed sign or swap (it is moved back here), and a record whose country GBIF took from the coordinates. la-pipelines also keeps a bitmap in front of the country and province layers to save lookups; here every point goes to the layer, which gives the same answer unless the bitmap and the layer disagree. Looking up 20,000 different points takes 13 s, and the answers are kept in memory for the whole run, as are the sampled values: a very large dataset will need them written to disk.

`lat_long` is the text Java gives the two numbers, so a longitude within a thousandth of Greenwich is written with an exponent (`40.7188,-8.0E-4`, as in production).

**What the comparison asked of the node's services.** The collectory, the names service, the lists tool, the sensitive data service and biocache-service were only read. `--sampling` is not a read: it starts jobs in the spatial service (four for dr320, one for each of the small resources), as la-pipelines' own sampling does at every load. Matching the 50,066 records of dr320 against the node's names service takes seven minutes; `--names-cache FILE` keeps the answers, so a later run of the same data does not ask again.

#### The ids of the records

la-pipelines gives a record a random UUID the first time it sees the record's unique key, and keeps the pair. The key is the data resource and the values of the terms the collectory names for it (`connectionParameters.termsForUniqueKey`, most often `occurrenceID`), joined with `|`; a term without a value is left out, and a default value of the data resource counts. `gbif2biocache ids --ws <biocache-service> --data-resource dr320 --out ids.tsv` reads each record's key and id from a running index, and `--ids ids.tsv` makes `convert` and `load` reuse them. Checked on dr320: 50,066 ids read in 17 requests, none repeated; after the load, no record got a new id, and the index holds 50,066 documents with the ids production has. The report counts the records that got a new id and those that share a key with another record of the export (they would take each other's place).

For a whole portal, reading the ids from the index is slow and loads the portal (a search cannot be paged past 5,000 records, and each data resource is read apart: tens of thousands of requests for 62 million records). la-pipelines keeps them in its own identifier files, and that is the source to use; reading those files is not written yet. The repatriated resource is a case of its own: its key in production is the gbifID, held in `occurrenceID` (`--ids-key gbifid`).

#### Images: three resources that have them

dr810 (960 records, 2 with images), dr1006 (4,594 and 222) and dr298 (3,538 in production and 117) were converted with `--images` on the node's image-service, loaded into the local Solr and compared.

- **Which images a record has: the same.** In dr1006 the 222 records have the same ids in `imageIDs` as in production, and `multimedia` and `multimediaLicense` are equal in all of them; in dr810, the 2. One record of dr1006 has two addresses of a file the image-service holds once, and production has that id twice: the first run here had it once, and that is corrected (rule 11).
- **`imageID`, the image a record shows first: another one in 61 of the 222 records of dr1006 and in 23 of the 117 of dr298.** All of them are records with several images. Production takes the first of a list whose order follows no rule: in dr1006, of the 178 records with several images, 108 have the published order, 36 a rotation of it and 34 another order; in dr298, of 38 such records, 15 have the published order, 20 a rotation and 3 another order. la-pipelines builds that list with a `GroupByKey`, which promises no order. Here it is the published order, so the first image is the one the publisher put first.
- **An address two records share: production gives the image to one of them, and here it went to the other.** dr298 has two such addresses. In production one record has both images and the two records that share them have none; here those two have one each (119 records with images here, 117 there). la-pipelines takes "the first" record of an unordered group, so which one it is cannot be copied; two cases do not show a rule.
- **dr298 is not the same data on both sides:** GBIF has a later version (4,197 records; 668 are not in production), so only the image fields of the 117 records were looked at. It was run before the correction of the repeated id, which changes nothing in it (no record there has one).
- **`imageUrl`, `thumbnailUrl` and the other addresses** differ in every record: biocache-service makes them from `imageID` and its own configuration, and the local one points to no image-service.
- dr810 showed differences that are not about images: see the next section.

#### What those resources showed besides: continent, hub names, dates

Rules that no resource before had met, all corrected. dr311 (409 records, all published with a continent and coordinates), dr984 (404), dr253 (33), dr1008 (37) and dr359 (2,896) were added to check them.

- **Continent.** The rule here was "the continent GBIF gives, when the record was published with one". Production says otherwise, and la-pipelines' code says why (rule 4, *Continent*). Checked three ways: every published continent text the node has is read here as production read it (24 texts it took as a continent, 48 it did not, 27 on records without coordinates); for the 7,623 records without coordinates of the test exports the rule gives the continent and the issues GBIF gives, which runs the same code; and dr311 and dr810, converted again, have `continent` and `geospatialIssues` as production (dr311: 169 fields equal in every record, `assertions` among them, and only `speciesSubgroup` differs, from the names service).
- **An exception that is not copied:** 10,608 records of the node have coordinates, a continent and the mismatch issue at once, all of them in a series of monitoring datasets (dr1058, the one looked at, is a sampling-event dataset). Why was not found out; here those records lose their continent.
- **Hub names.** la-pipelines indexes `dataHubUid` and never `dataHubName` (no record of the node has it); the name was written here. Corrected; it showed in the first resources that belong to a hub.
- **Dates written day first.** la-pipelines reads a date of numbers with the day first (`defaultDateFormat: DMYT,DMY`); GBIF, given no order, leaves unread a date that can be read both ways ("08/04/2021") and flags it. Now such a date that GBIF left unread is read day first (rule 4, *Dates read day first*). What it reaches in the node, at most (records production read from a text of that form, whether or not GBIF reads it too): 6,076 with an `eventDate` and no day and month columns (4 resources), 10,250 with a `modified` (6) and 5,118 with a `dateIdentified` (14); and 194,844 where the columns give the day, which at most lose `RECORDED_DATE_INVALID`. Checked on four resources: dr810 (`modified` in its 960 records, the issue in 180), dr1008 (37 records, `modified` and `dateIdentified`), dr253 (33) and dr359 (2,896 satellite fixes with dates like "1/9/2011 10:00:00": 702 records had no date here before, and now 187 fields are equal in every record, `eventDate`, `datePrecision`, the issues and the duplicates among them). After it, the issues of the four resources differ from production only in those of the taxon match, and in one record of dr810 (a date of 1861) that has `RECORDED_DATE_INVALID` there and not here, which was not looked into.
- **Date texts.** `modified`, `dateIdentified` and `georeferencedDate` are stored as Java writes a date and time, without the seconds when they are zero ("2012-04-10T00:00"): no record of the node has ":00" there. This tool added the seconds; corrected.
- **`higherGeography`.** la-pipelines keeps only the published one, as `raw_higherGeography` (9.8 million records, and none with `higherGeography`); GBIF's was written here too. Corrected.
- **The resources checked before are unchanged:** dr320, dr650, dr956, dr1122 and dr1373, converted again with these rules (without the sampling), give the same documents as before, field by field.
- **Not the same data:** dr810 and dr984 also differ in the taxon of part of their records (`matchType` in 296 of 960 and in 115 of 404), as dr650 did: the names service has changed since production matched them.

### Names index: where `lft` and `rgt` come from

`lft` and `rgt` number the taxonomy tree so that everything under a taxon is one range. Nothing in GBIF's export has them, and they are not a property of the taxonomy: they are assigned when a portal's name index is built.

- **Who assigns them.** ALA's index builder (`DwcaNameIndexer` in ala-name-matching, `generateIndex` and `addIndex`): it walks the tree from each root, depth first, and gives every accepted taxon its left and right value. Synonyms get none. The builder also writes `idmap.txt` next to the Lucene folders (`taxonID, scientificName, taxonomicStatus, left, right, acceptedNameUsageID`), and takes the `idmap.txt` of an earlier build (`--idmap`) to try to reuse its values.
- **Who builds the index for a portal on GBIF's taxonomy.** gbif-taxonomy-for-la: it downloads the taxonomy archive, repairs it, and runs that builder (`--namematching-index`). It has no `lft`/`rgt` code of its own. With `--atlas-index` it also runs atlas-index's `names-extract`, which exports from the built index `lsid-left-right.csv` and `lsid-vernacularName.csv` (and `lsid-speciesGroups.csv`, which the script deletes).
- **So the values belong to one build.** A portal's `lft` and `rgt` can only be reproduced from the very index its names service runs, never from the taxonomy alone.
- **Species groups** are computed by the names service from `groups.json` and `subgroups.json`: each group names taxa, the service looks them up in the index, and a taxon is in the group when its `lft` falls in one of those ranges. The files must fit the index: ALA's default names classes of fishes that the GBIF backbone of 2023 does not have, so no fish gets "Fishes" with it.

#### Checked with a local names server

`scripts/names-up.sh` starts ala-namematching-server on 127.0.0.1:9179 with a name index and, optionally, the portal's group files. The index is only read. Run on Java 21 with the index built from the GBIF backbone of 2023-08-28 (the one whose `idmap.txt` has the same values as the production index for the 40 taxa looked up):

- `convert --namematching http://127.0.0.1:9179 --match-by id`: 0 unmatched taxa in 4,866 and 9,831 records; 4 s and 8 s, as each distinct taxon is asked once.
- `parity` with it: `left`, `right` and `speciesGroups` equal in 400 of 400 records of dataset 1, and in 381 of 381 records of dataset 2 that have the same taxon.
- `speciesSubgroup` is indexed by the portal but its search answer leaves it out, so it was compared through a facet, record by record: of 91 records chosen to cover the 52 distinct subgroup lists, 88 are equal, 2 have no subgroup here and "Not supplied" in the portal's facet, and 1 is a synonym record, as above.
- Two things had to match the portal for that: the group files (with ALA's default `groups.json`, 147 of 399 records differed: the ones looked at lacked "Fishes") and the server build. Release 1.8.1 (the one gbif-taxonomy-for-la downloads) gives the same groups but no subgroups with these files; a 1.9-SNAPSHOT build left out the parent group "Animals"; the build that gave everything above is a locally patched jar whose patch is not recorded here, so the subgroups result cannot yet be repeated from a release.

#### A search by taxon

biocache-service does not search a taxon id as it is: it asks its names service for the taxon's `lft`-`rgt` range and searches that range (`lsid:` is an older name for `taxonConceptID:`, from `pipelines-field-config.json`). `scripts/e2e-up.sh` with `NAMES_INDEX` and `NAMES_JAR` gives the local biocache-service 3.8.1 the local names server. With both datasets loaded (14,697 records):

- `lsid:<id>` for 48 taxa, six of each rank from kingdom to species and the record's own taxon: the count biocache-service gives equals the number of records with that id anywhere in their classification, in all 48.
- **Records converted without `--namematching` are not found by their taxon at all** once biocache-service has a names service: they have no `lft`. So `--namematching` is not optional for a real portal. The same holds for the production records that hold a synonym without `left` (above).

#### For a portal on Catalogue of Life

gbif-taxonomy-for-la now builds from COL XR by default, and the export's unprefixed taxon columns are Catalogue of Life keys. Checked: every `taxonKey` and `acceptedTaxonKey` of both datasets (16 and 500 distinct keys) is a `taxonID` with `left` and `right` in the `idmap.txt` of the COL XR index of 2026-07-23. So for such a portal the default checklist columns and `--match-by id` line up; nothing else of that path has been run.

#### Without a names server

Not built. `idmap.txt` alone gives `lft`, `rgt` and the accepted taxon of a synonym, and `names-extract` gives the species groups per taxon, so a conversion could read those files and need no Java at all. The price: `names-extract` does not export subgroups, and working the groups out here would mean copying the service's name lookups. The test for it would be equal output to the names server for every taxon of both datasets.

### Two things to know before loading into a real portal

1. **Sensitive species keep their exact coordinates unless `--sensitive` is given.** A portal that generalises them has to be loaded with it; `load` refuses a Solr on another machine without it. In dataset 2 it was 18 of the 458 records looked up. What of that step is checked against production and what is not is under "Not checked".
2. **Dates in a portal whose la-pipelines runs outside UTC:** give `--time-zone` the zone of that machine (`Europe/Madrid` for the node), or the index has two conventions for `eventDate`. Without the option dates are read as UTC.
3. **One load at a time per collection.** Solr's commit and rollback are of the whole collection, not of one client. A commit by anyone publishes a load that is half way, and a rollback by anyone discards the documents another load has sent and not committed. Seen here: the tests, which make Solr refuse a load to check the rollback, ran against the local Solr during a load of 941,835 records, and that load ended with an error and 284,088 of its documents in the index. Conversions can run several at once; their loads into one collection cannot. The exception is `send --replace none --no-commit`: it removes nothing and commits nothing, so several of those can send at once (8 did in the run of the whole index) as long as nobody else commits or rolls back before the one commit at the end. In that run the collection's own timed commits showed the documents as they arrived: fine for a new collection nobody reads, not for one a portal reads.
4. **A data resource is replaced whole, also what another tool loaded into it.** The documents of la-pipelines have no dataset key and other ids. `load` on a data resource they are in removes them all, and for a resource many datasets share (the repatriated one) that is every dataset, not the one being loaded. `--replace dataset` refuses such a resource, because it would leave each record twice. So a shared resource is either all from this tool or all from la-pipelines; the safe way is a new collection, compared with the old one before the alias moves.

### ala-hub on the local index

ala-hub 8.3.0, the version the node runs, was started on the local biocache-service (`scripts/hub-up.sh`) with dr320, dr650, dr1368 and the other test resources loaded. The search page lists the 50,066 records of dr320 with its facets, and the page of a record shows its dataset, taxonomy, place, data quality tests and the published values next to the processed ones. Seen in a browser, not tested by a program; the map tab and the downloads were not looked at.

### A run of the whole index

Run on 2026-12-28 on a machine of the node's pipelines cluster (16 cores, 28 GB of memory, no swap), into a collection of the node's SolrCloud made for the trial (5 shards, one replica each, production's configuration). The alias the portal reads and its collections were only read.

**What went in.** Every data resource of the node whose dataset has an export in the bucket: 437 of the 509, with 38,651,318 records. Left out: the repatriated resource (22.5 million records, see "The repatriated resource" below) and 71 resources without an export (1.3 million). No sampling (`--sampling` starts jobs in the portal's spatial service) and no duplicates in the index (`cluster` was run apart, see below). The options: `--match-by verbatim --time-zone Europe/Madrid --geocode … --lists … --no-outlier-layers --sensitive … --images …`, and the ids of la-pipelines.

**How.** Two scripts around the tool, now in `scripts/whole-index` with the ones that compare (the names of the machines they ran on taken out):

- A driver that, for each resource, downloads its export, reads its ids from la-pipelines' identifier files in HDFS into a file (`ids`), and converts it. A resource of 300,000 records or more is converted in parts of about 200,000, some of the export's Parquet files each (16 resources, 166 parts): one process converts 500 to 650 records a second on that machine, so the largest resource alone (9.4 million) would take 4 hours in one piece. 9 to 13 conversions ran at once.
- A sender with 8 streams of `send --replace none --no-commit`, each to a Solr node in turn, and one commit at the end.

**Twice.** The first pass (01:57 to 04:58, with five restarts to change the scripts and the tool, see below) showed five rules to correct; the second (05:28 to 07:04) ran with them, over the same downloads, ids and cache of names. The collection holds the second: no document in it is older than its start. What the comparison then still showed (rules of dates, in 47 resources with 1.6 million records) was converted and sent again after it. So the collection is of three versions of the rules: the second pass, and for those resources the rules of dates found after it. The rule of the two dates compared was then counted in the files of the 408 resources; the last ones (a text and columns that disagree, a day of the year written as a date, the three zeros) were checked on the resources where they showed and not run on the others. Two resources were left without their correction that night, for a slip in the script and for the hour: dr999 (1,027 records without `GEOREFERENCE_POST_OCCURRENCE`) and dr467 (854 without `RECORDED_DATE_INVALID`). They were converted again and sent later that day (17,863 documents, the same ids): the collection has 38,651,318 documents as before, and both have production's counts in those measures (dr999: 1,027 records with `GEOREFERENCE_POST_OCCURRENCE`; dr467: 857 with `RECORDED_DATE_INVALID`, and the same records with a year, a month and an `eventDate`).

**What came out.**

- 587 files with 38,651,318 documents, none failed. Solr counts the same number, so no two records share an id.
- 408 of the 437 resources have the same number of records as production (33,453,940 in all), and every one of those records keeps the id it has there.
- The other 29 have 5,197,378 records here and 4,947,423 in production, with 665,687 records that have no id in la-pipelines' files: their publishers changed them since production loaded them.
- The identifier files hold 47,862,380 ids; 9,461,017 are of records that no longer exist.
- The index takes 50 GB (10 GB a shard) with one replica.
- While it ran, the load average of the Solr nodes stayed under 5 and a control query on the live collection took 0.01 to 0.6 seconds.

**Compared with production.** Each of 54 fields was counted by value (a facet) in both collections, over the 408 resources with equal counts. That compares totals, not record by record: two differences that cancel out do not show.

Equal in every value after the second pass: `establishmentMeans`, `degreeOfEstablishment`, `sex`, `taxonomicStatus`, `occurrenceStatus`, `dataProviderUid`, `dataHubUid`, `multimedia`, `lifeStage`, `stateConservation`, `georeferenceVerificationStatus`, `waterBody`, `islandGroup`, `island`, `identificationVerificationStatus` and the two layers that are filled without sampling (`cl10925`, `cl10927`). `typeStatus` differs in one record.

Different because the rule here was wrong, and corrected since (each checked again on resources that have the case; the rules are in "The rules"). The first five showed in the first pass, the others in the second:

| Field | Records | What was wrong |
|---|---|---|
| `establishmentMeans`, `degreeOfEstablishment`, `pathway` | 11.4 million, 1.8 million | The node's vocabulary files, of 2022, name the concepts with a capital (`Native`) |
| `sex` | 15,900 | la-pipelines reads the published text with its own dictionary, not GBIF's vocabulary |
| `typeStatus`, `TYPE_STATUS_INVALID` | 1,800; 1,585 against 3,446 | The same: its own reader, value by value |
| `country` | 1,569 | `ZZ` is `unknown or invalid` |
| `RECORDED_DATE_MISMATCH`, `year`, `month`, `datePrecision` | 97,887 against 466,206; 7,400 to 35,000 | Columns that make no date (rule 4): GBIF now reads a partial date from them, the node's la-pipelines none. After the second pass 450,990 against 466,206, and 15,100 of those are of a resource whose publisher changed its dates |
| `ID_PRE_OCCURRENCE` | 14,460 against 30,277; then 30,292 | A date of a year or a month alone counts from its first day |
| `GEOREFERENCE_POST_OCCURRENCE` | 1,360 against 4,374; then equal in every resource converted again | The same, and `georeferencedDate` is read day first |
| `RECORDED_DATE_INVALID`, `RECORDED_DATE_MISMATCH` | about 1,450 | A text and columns that disagree, a day of the year written as a date, and a year, month and day of 0 (rule 4) |

Different because of something outside this tool:

| Field | Records | Cause |
|---|---|---|
| `speciesGroup`, `speciesSubgroup`, `matchType`, `taxonRank`, `kingdom` to `family`, `speciesListUid`, `countryConservation`, `sensitive` | 364,000; 628,000; 111,000; under 0.01 %; 4,400 | The names service answers differently today than when production was indexed. It gives no `Fishes` or `Reptiles` group (*Salmo trutta* is only `Animals`; production has 459,000 and 145,000 records in them). It also changes which records are sensitive, both ways: 46,026 generalised here against 41,636, but in one resource 499 records published as subspecies of one plant of the list are generalised in production, where they matched that species, and not here, where the service gives them other species that are not in the sensitive list |
| `year`, `month`, `eventDate` of sensitive records | 15,844 in the largest resource | Production's sensitive records of September 2026 have no day, month or `eventDate`; the sensitive data service's rules keep dates today, and that is what is written here |
| `MISSING_GEODETICDATUM`, `CONTINENT_COORDINATE_MISMATCH`, `geodeticDatum`, `license`, `basisOfRecord`, `country`, `stateProvince` | 1,006,768 in one resource; 6,114; 495; about 770 | The publisher changed the data and the number of records stayed the same |
| `collectionUid`, `institutionUid` | 34,251 | Three resources now publish `EBD-CSIC` where they had `EBD_CSIC`, and the collectory has no mapping for the new code |
| `continent` | 10,609 | The known exception: records that keep a continent with coordinates |
| `cl2` and the other sampled layers | all | No sampling in this run |
| `hasUserAssertions` | 15 | Annotations live in the portal's store (rule 12) |
| `TAXON_ERROR` | 10,320 in production, 2 here | Production's records of one resource have it (10,045): the names service gave an error for them when they were indexed, it seems; it answers for them today |
| `MULTIMEDIA_URI_INVALID`, `MULTIMEDIA_DATE_INVALID` | 780, 21 | Not written by this tool |
| GBIF's issues of geological time (`ERA_OR_ERATHEM_AND_PERIOD_OR_SYSTEM_MISMATCH` and three more) | 134 | la-pipelines 2.19 does not have them; left in |
| `RECORDED_DATE_INVALID` in five small resources | about 190 | Not found out |

**What went wrong on the way,** and what changed in the tool for it:

- `send` deleted the data resource on every call and committed after every file, so the parts of one resource removed each other and a commit that took over two minutes made the client send the file again. Now `--replace none` and `--no-commit`, and a commit may take 30 minutes.
- A dictionary of 9.5 million ids took 5 GB in each process: `ids` writes them to a file that is looked up on disk.
- Seven conversions of 4.5 GB each used up the memory and the kernel stopped two of them. The reader of the nested layout now uses two DuckDB threads (2 GB a process, the same documents), and the driver starts conversions one at a time.
- Several processes opening the cache of the names service at once got "database is locked": they now wait up to two minutes.
- Two Solr nodes were restarted by maintenance that had nothing to do with the trial while it loaded. With one replica a shard was gone for that time and the sends to it failed. The sender now waits until the collection is whole and sends the file again; the same ids again do no harm.

**Duplicates.** `cluster` over the 587 files, on the same machine after the load: 66 minutes in one process, 12.5 GB of memory at most (`--memory 12`), 3 GB of work on disk and a file of 4.3 GB for `send --clusters`. It found 9,219,443 records in a cluster (2,061,493 representative, 7,157,950 associated; 8,893,546 `SAME_DATASET`, 355,941 `DIFFERENT_DATASET`), from 7,845,148 relations in 2,912,056 groups of candidates; 37,326 groups of 50 candidates or more were not compared. Production, without the repatriated resource, has 9,316,584 (2,111,831 and 7,204,753; 8,932,068 and 420,231). The two are not the same set: production has 71 resources more and compared its records with the repatriated ones too. Not loaded into the collection, and not compared record by record. It read the files while 50 of them were being written again with the rules of dates, so a few records went in with the dates of before.

**The repatriated resource.** Production's has 22,497,743 records of 2,008 GBIF datasets, with the gbifID as `occurrenceID`. 170 of those datasets have an export in the bucket and hold 20,937,578 of its records (93 %): 6 with a slice of Spain (20,555,643 records, 13.4 GB to download; eBird is 16.9 million of them) and 164 with the whole export only (381,935 records, 4.4 GB, to be filtered with `--country ES`). The other 1,838 datasets (1,560,165 records; the largest has 169,355) are not in the bucket. Not run, but for 300 records of one of the small datasets, converted with `--country ES` and compared with `parity`: the taxonomy, the coordinates, the country, the year and the month were equal in all of them, and `eventDate`, the licence, the assertions, the published name and codes, and the institution and collection differed in all of them. So production's resource was loaded from another input than the publisher's text (a GBIF download, it seems: its `occurrenceID` is the gbifID), and its documents will not be equal field by field to ones made from these exports. Not verified either: that the 16.9 million records production has under a publisher's address instead of a dataset key are the eBird dataset, and that their ids go by gbifID; no eBird record was converted. Two things to expect: GBIF has 35.0 million eBird records of Spain today, not the 16.9 million production loaded; and it has about 1,050 more datasets with records in Spain published from another country (about 10.9 million records, 8.3 million of them in one dataset that is not in the bucket) that production's resource does not have.

### Not checked
- **A record without coordinates that was published with a continent** (2.0 million in the node): the rule is la-pipelines' code and unit tests; none of the resources loaded has one.
- **Sounds and videos, and a medium whose address is the image-service's own.** Production has no record with `soundIDs` or `videoIDs`, and the three resources with images have none of those addresses: in unit tests only.
- **Duplicates between two data resources, and the 50-candidate limit as production meets it.** The check ran inside one resource at a time. A group of candidates that has fewer than 50 records here can have 50 or more with the records of other resources, and then production compares none of them: in dr320 no such case showed (every relation production has inside the resource is found here), but only the whole collection can show the reverse, pairs found here that production never compared. `DIFFERENT_DATASET` was written in unit tests only.
- **The duplicates of the whole index, record by record.** `cluster` ran on the 38.65 million records of the run of the whole index (66 minutes, 12.5 GB of memory with `--memory 12`) and its totals are near production's, but its result was not loaded nor compared record by record; and the 22.5 million repatriated records, which are in production's clusters, were not in it.

- **`sensitive_*`.** biocache-service does not return those fields to an anonymous reader, so what production holds in them was not seen.
- **Withheld records, a species in two lists, and the issues of a report** (`SENSITIVITY_REPORT_INVALID`, `SENSITIVITY_REPORT_NOT_LOADABLE`: 859 records in production). In unit tests only.
- **The sentence of `dataGeneralizations` in most of the index.** The node's service gives today a category of "Endangered" and a zone of "Spain", which make "Record is Endangered in Spain. Generalised to 10km by…": that is what this tool writes, and what dr1373 (processed in November) and dr339 have in production. The other 342,786 sensitive records say "Record is Spain in Endangered…", the two the other way round, also for a species the service answers well for today (*Milvus milvus* in dr1368). Why was not found out: the dates of the records do not tell (dr339 was processed the same night as resources with the other sentence). A resource with the other sentence differs in that field alone.
- **ala-hub and the species pages** on top of this index. Only biocache-service's API was called.
- **ala-hub's species pages themselves.** The search they make (`lsid:`) is checked, see "Names index"; the pages were not opened.
- **Synonyms in the checklist columns.** In both datasets every record's key was already the accepted one, so the branch that prefers the accepted usage ran only in unit tests. Against the names server, one synonym id was looked up and came back as its accepted taxon with that taxon's `lft` and `rgt` (a live test keeps it).
- **A date of a year or a month alone in the flat layout.** The rule that leaves `eventDate` empty was checked on the pipelines layout; the two flat test datasets have only full dates.
- **The repatriated resource and sampling at the size of the index.** The run of the whole index left both out (see "A run of the whole index"): 22.5 million records, and the layer fields of all of them.
- **The whole index record by record.** That run was compared with production by the counts of each value of 54 fields; record by record only the samples of "Compared with a production index" were.
- **Downloads** from biocache-service (they need more of its configuration than the local stack has).
- **A load that fails half way in SolrCloud.** SolrCloud has no rollback: a load that Solr refuses half way leaves uncommitted changes there, and the error says so. The run of the whole index loaded a SolrCloud collection, with `--replace none` and files sent again when a send failed; `load`'s own delete-and-add was run on the single local node only.
- **That the local biocache-service contacts nothing outside.** Its configuration points every other service to a closed local port; its network traffic was not watched.

### Where the rules were read

`IndexRecordTransform` was read in a checkout of gbif/pipelines at `6cc342357` (branch `la-module-update`, February 2026), not at the commit the Solr schema is pinned to (`ede867d7` of AtlasOfLivingAustralia/pipelines). The comparison with production is what backs the field values, not the reading.

## What a complete index would take

Measured on 2026-12-27 against registros.gbif.es: 62,246,706 records in 509 data resources. Its index has 385 fields; the two test datasets converted here fill 156. Of the 248 others:

- **125 are filled by the existing rules** when a dataset has the term (`locality`, `recordedBy`, `sex`, `habitat`…). The test datasets did not have them. Not checked field by field.
- **8 are copies Solr makes** (`text`, `text_*`). Checked in the local Solr.
- **11 are counts** (`assertionsCount`, `geospatialIssuesCount`, `multimediaCount`…) that Solr fills with a chain of update processors in la-pipelines' `solrconfig.xml`. The local configset took its `solrconfig.xml` from ala-install, which has no such chain, so they are empty here (checked). Using la-pipelines' file fixes it.
- **104 need something this tool does not do.** By what they need, with the share of production records that have the field, and the step of la-pipelines that does it today:

| What is missing | Fields | Records with it in production | What it needs | In la-pipelines |
|---|---|---|---|---|
| Attribution from the collectory | `dataProviderUid`/`Name`, `dataResourceName`, `contentTypes` (100 %), `institutionUid`/`Name`, `collectionUid`/`Name` (97 %), `dataHubUid` (16 %) | all | The collectory's data resources and its lookup of institution and collection codes: reads of its web service | Part of interpretation |
| Values derived from fields already here | `geospatialIssues`, `datePrecision` (100 %), minimum and maximum depth and elevation (1 to 9 %), `nameType` (63 %; the names service gives it for a search by name, not by id) | all | Rules in this tool, read from la-pipelines | Part of interpretation |
| Marine or terrestrial | `biome` | 93 % | la-pipelines' own geocode layers, looked up by coordinate | Part of interpretation |
| Sensitive species | `sensitive`, `generalisationInMetres`, `generalisationToApplyInMetres`, and the rounded coordinates | 0.6 % (347,519) | The portal's sensitive data service. Few records, but it cannot be left out | `ALAInterpretedToSensitivePipeline`, on interpreted records |
| Species lists and conservation status | `speciesListUid` (34 %), `countryConservation` (33 %) | a third | The portal's lists tool, joined by taxon | `SpeciesListPipeline`, on interpreted records |
| Images | `imageID`, `imageIDs`, `multimedia`, `multimediaLicense` | 0.2 % (152,690) | The flat export has no multimedia table; the nested one has the items (see below). The images must be loaded into the portal's image service to get their ids | `ImageService…Pipeline`, on interpreted records |
| Sampling | 58 `cl*`/`el*` layer fields | 85 to 90 % | The value of each of the portal's layers at each distinct coordinate | `SamplingPipeline`, **on index records** |
| Duplicates | `duplicateStatus`, `duplicateType` (31 %), `isDuplicateOf` (22 %), `isRepresentativeOf` (9 %) | a third | Records of the whole index compared with each other | `ClusteringPipeline`, **on index records** |
| Outliers | `outlierLayerCount`, `distanceFromExpertDistribution` | filled in every record; how many with a value other than the default was not counted | Statistics per species over the sampled layers, and the expert distribution layers | `ALAReverseJackKnifePipeline`, `DistributionOutlierPipeline`, **on index records** |
| Annotations by users | `userAssertions`, `hasUserAssertions`, `userVerified` | 15 to 19 records | They live in the portal's own store | biocache-service's `/sync`, not la-pipelines (rule 12) |

Fields that are here but differ from production (assertions, `stateProvince`, the raw codes, licence, dates, synonym records) are in "Compared with a production index" above. A complete index has to settle those too.

**What of that table is done since** (each checked against production, see "The baseline"): the attribution, the derived values, `biome`, the species lists, the sampling, the counts (la-pipelines' update chain is now in the configset) and, for a portal without outlier layers as this one, the two outlier fields; sensitive species (the fields of the step on dr1373, the generalised points and their layers on dr1368, records already generalised on dr650); and duplicates (dr1122 equal; dr320 as far as one resource alone can show). Images are written and wait for a resource that has them to be checked. The annotations by users are biocache-service's, not the conversion's (rule 12).

### Two ways to get there

"Index record" is la-pipelines' name for the record just before Solr: a map of field names to values, kept as AVRO files. It is what this tool builds as a Solr document. Sampling, duplicates and outliers read those files, and `IndexRecordToSolrPipeline` joins their results and writes to Solr (read in the code; not run).

1. **Write index records and let la-pipelines finish.** This tool would write la-pipelines' AVRO instead of loading Solr, and la-pipelines' own steps would add sampling, duplicates and outliers and index, as they do today. Those three blocks then cost nothing to build and are the same as production by construction. What is left to build: the first six rows of the table, and the AVRO writer. The price is that la-pipelines, with its Spark jobs, stays in use for the second half.
2. **Do everything here, without la-pipelines.** All ten rows. Sampling is calls to the spatial service; duplicates and outliers are analyses over the whole index that would have to be written again and shown equal to la-pipelines'.

**Way 2 is the one taken since:** sampling (rule 6), sensitive species (rule 9) and duplicates (rule 10) are written here. The sizes below are the estimates made before that.

Rough sizes, as working days of the kind done so far (written, and checked against production). They are estimates, not measurements:

| Block | Days |
|---|---|
| Counts (la-pipelines' `solrconfig.xml`), derived values, `nameType` | 1 to 2 |
| Attribution from the collectory (done) | 1 to 2 |
| `biome` | 1 |
| Species lists and conservation | 1 to 2 |
| Sensitive species | 2 to 4 |
| Images | 3 to 5 |
| AVRO index records for la-pipelines (way 1 only) | 2 to 3 |
| Sampling (way 2 only) | 3 to 5 |
| Duplicates (way 2 only; done) | 5 to 10 |
| Outliers (way 2 only) | 5 to 8 |
| Size: per-record work moved into SQL, datasets side by side, a run of millions, SolrCloud | 5 to 10 |
| Updates: datasets that change, records that disappear | not sized: it depends on what GBIF publishes about changes (one of the asks) |

That adds up to 13 to 24 days by way 1 (about 3 to 5 weeks) and 24 to 44 by way 2 (about 5 to 9 weeks), without images and updates.

### The input: two buckets, two layouts

GBIF publishes these exports in two places, and they are not the same:

- `s3://gbif-pipelines-experimental`: the pipelines layout (`<datasetKey>/<attempt>/Occurrence/`, schema `occurrence` 1.0.0, one struct per part of the interpretation and the record as published in `verbatim.coreTerms`). **This is where the node's data is.**
- `s3://gbif-pipelines-experimental-2`: the flat layout 1.2.0 this tool was first written for. It has 3,514 datasets and none of the node's own. An earlier version of this page looked only here and wrongly said the node had no exports.

What `gbif-pipelines-experimental` has of the production index, checked on 2026-12-27:

- **The node's own data resources:** 437 of the 463 that carry a GBIF dataset key have a finished export: 38.4 of their 39.7 million records, 13.2 GB of Parquet. The 26 others hold 1.28 million records.
- **The repatriated resource** (22.5 million): GBIF counts 22.6 million such records in at least 1,000 datasets. Of the 1,000 largest (99.9 % of the records), 119 are in the bucket with 11.5 million records (51 %), 8 of them as a slice for Spain of a global dataset (iNaturalist, Observation.org: 10.5 million). Of the 11.1 million missing, 8.3 million are one dataset.
- 45 small resources (71,290 records) have no GBIF dataset key in the collectory: those can only come from the publisher's archive, as today.
- **In all, about 50 of the 62.2 million records (80 %)** have an export today: the 38.4 million of the node's own resources and the 11.5 million repatriated ones. This tool reads both kinds since it takes `--country`. **Reading them is not replacing the repatriated resource:** production's holds 22.5 million records loaded by la-pipelines, which can only be replaced whole, and the bucket has 11.5 million of them. Moving that resource to this tool today would drop about 11 million records.

#### Country slices and a data resource many datasets share

A national portal keeps the records other countries publish about it in one data resource (here `dr603`). Three pieces serve that:

- **`--country ES`** on `fetch`, `convert`, `load` and `parity`. When the export has a slice of every country asked for (`country_splits/Occurrence/ES/`), only those are downloaded and read. When it has none, the whole dataset is, and the records are filtered by `countryCode`. An export that has only slices, read without a country, is an error that says so.
- **The GBIF dataset key in every document** (`dynamicProperties_gbifDatasetKey`).
- **`load --replace dataset`** replaces the documents of that dataset only. Without it, a load that would remove other datasets of the resource is refused; with it, a resource that holds documents without a dataset key is refused (see "before loading into a real portal").

Run on the local Solr, into `dr603`, after a dataset of 4,866 records already there:

| Step | Result |
|---|---|
| `fetch --country ES`, ICES trawl surveys (`03d14189`) | Attempt 56, the slice of Spain only: 415 MB in 39 s |
| `fetch --country ES`, a dataset without slices (`83de99ee`) | The whole dataset, 329,946 records |
| Load the slice without `--replace dataset` | Refused: "dr603 holds 4866 documents of other GBIF datasets"; nothing changed |
| Load the slice with `--replace dataset` | 941,835 documents, all `ES`, no taxon without `lft` |
| Load the whole dataset with `--country ES --replace dataset` | 96,330 of its 329,946 records, all `ES`, no unmatched taxon |
| Load the slice a second time | Still 941,835 of that dataset, each id once |
| `dr603` at the end | 1,043,031 = 4,866 + 941,835 + 96,330 |

Both counts equal the rows of the Parquet for Spain and GBIF's own count for `country=ES` on the same day. The time of the large load was not measured: the first run was the one the tests broke (see "One load at a time").

Not run on real data, only in unit tests: two countries at once, and a dataset that has a slice for one of the countries asked for and not for the other (then the whole dataset is read and filtered).

This tool now reads both layouts (`nested.py` turns a nested row into the same two flat dicts). Checked with the two test datasets, which are in both buckets with the same attempt: the documents are equal field by field except where the layouts carry different data.

| Field | Difference between the layouts | Why |
|---|---|---|
| `firstLoadedDate` | Every record | The flat export only has the date of the last crawl; the nested one has the date GBIF first loaded the record, which is what the field means |
| `license` | Missing from the nested layout when the record has none | The flat export fills in the dataset's licence; here it must come from the attribution map |
| `minimumDepthInMeters`, `maximumDepthInMeters` (and elevation) | Only in the nested layout | The flat export leaves them out |
| `measurementType` | Only in the flat layout | It comes from an extension; the nested reader does not read extensions yet |
| `dateIdentified` | 3 of 4,866 records | A date without time here, with `T00:00:00` there |

Also seen in the nested layout: `multimedia` items are there (6,227 of 9,831 records of one dataset), so images are not blocked on GBIF; `location.biome` and `temporal.datePrecision` exist in the schema but are empty in the three datasets looked at.

### How long it takes

Measured on a laptop (16 threads, 58 GB) with a dataset of 1,006,768 records (323 MB of Parquet, nested layout), the names server on the same machine and a single-node Solr 8.9 in Docker:

| Step | Measured |
|---|---|
| Download | 323 MB in 22 s (about 15 MB/s) |
| Convert, with the taxon lookups, one process | 806 s: 1,250 records a second |
| The same, 4 processes at once | 4,680 records a second in all |
| The same, 8 processes at once | 6,990 records a second in all |
| Send to Solr and commit, one stream | about 437 s (a run of convert and load took 1,243 s, less the 806 s of converting): 2,300 documents a second; 1.4 GB of index |
| Taxa without a match | 0 |

Field lookups were made to be remembered before these runs (the rate went from about 600 to 1,250 a second). The one-process runs still sorted the dataset, which took 10 GB of memory for this million; after them the nested layout was changed to be read in file order, and 100,000 records then went at the same rate with 2.7 GB. The parallel figures are from 100,000 records of that dataset in each process, in file order.

**Measured on the node, in the run of the whole index** (its second pass; a machine of 16 cores and 28 GB, 12 conversions and 8 streams to Solr at once, a SolrCloud of 5 nodes):

| Step | Measured |
|---|---|
| Convert and send 38,457,200 records (586 files) | 1 h 36 min from the first conversion to the last send: 6,640 records a second |
| Converting, summed over the processes | 59,796 s: 643 records a second each; at most 3.4 GB of memory in one |
| Sending, summed over the streams | 18,476 s: 2,080 documents a second each |
| The commit at the end | 46 s |
| Solr while it loaded | load average under 5 in each node; the live collection answered a control query in 0.17 s at most |

What that time does not have: the downloads (13.2 GB), reading the 47.9 million ids from HDFS and splitting the large resources, which the first pass had done; the names service, whose answers were already in the cache; sampling and duplicates; and the 23.6 million records that were not in the run. The documents replaced others with the same id, in a collection with one replica. The last 14 minutes went to 293 small resources with 0.6 million records between them: the driver started one conversion every 3 seconds, and each one reads the species lists and the collectory before its first record.

At that rate the 62.2 million records of production are 2.6 hours of converting and sending. The arithmetic made before the run, on the laptop's figures, was this:

What that gives for the 62.2 million records of production, **as arithmetic on those figures, not as a run**:

- Converting: about 2.5 hours with 8 processes on such a machine (14 hours with one).
- Loading into Solr: 7.5 hours in one stream to one node. Solr takes several streams and shards at once, which was not measured. la-pipelines' own Solr step takes 2.7 hours on the production cluster for the same index.
- Downloading: about 15 minutes for the 13.2 GB of the node's own resources at the speed seen here.
- Not in these figures: sampling, sensitive species and the other blocks of the table above, which do not exist yet.

For comparison, the la-pipelines jobs in the node's Jenkins, read on 2026-12-27. `Full-indexed-to-solr` is, by its own description, everything after ingestion: image sync, index, sample, jackknife, clustering, Solr and the validation report.

| Job | Build | Time |
|---|---|---|
| Interpret-all | last one that passed, 2024-07-12 | 1.1 h |
| Interpret-all | last one, 2026-09-29, failed | 4.4 h |
| UUID-all | last one that passed, 2024-07-12 | 0.7 h |
| SDS-all | last one that passed, 2026-09-30 | 2.0 h |
| Full-indexed-to-solr | its last five that finished, 2026-02 to 2026-11, all "unstable" | 3.7 to 6.4 h |
| Solr (inside the one above) | 2026-12-16 | 2.7 h |
| Sample-dataset (inside it too) | 2026-12-16 | 1.6 h |

So a full run of la-pipelines is roughly 7.5 to 13.5 hours today (interpretation, uuid, sensitive data, then everything after ingestion). What this tool would replace is the first part and the index step: reading the archive, interpreting, the uuids and building the index records. By way 1 above the rest stays as it is (sample, jackknife, clustering, Solr: most of those 3.7 to 6.4 hours), plus the sensitive data step, which has to be written here.

**Each time:** `load` replaces one data resource at a time (delete, add, one commit), so only the datasets with a new attempt would need converting. But the bucket does not show that datasets get attempts one by one: of six datasets looked at, the attempts are dated 2026-12-04 and 2026-12-05 (one on 2026-12-07), which looks like GBIF writing everything again in one go. Until GBIF says how it will publish changes, count on converting everything each time: about 2.5 hours on such a machine for the node's own resources, plus the load.

Two limits found while measuring:

- `load` keeps the documents of a data resource in a temporary file before sending them (4.2 GB for this million). Where `/tmp` is memory, as on this machine, set `TMPDIR` to a disk. `send --replace none` sends without that file.
- The names server is asked once per distinct taxon by each process unless `--names-cache` gives them a file to share, as the run of the whole index did.

### Would Rust, or Rattle, make it faster?

Asked twice, so measured. dr320 (50,066 records) converted in one process with the names already remembered and the portal's layers for the place, without the sampling: **53 seconds, 945 records a second, all of it one core at 100 %**. Timed part by part, without a profiler (a profiler doubles the run and blames the many small Python calls more than their share):

- **41 %, 22 seconds: reading.** Not the Parquet, which DuckDB reads in a tenth of a second, but handing each nested row to Python as dictionaries: 19 seconds.
- **8 %, 4 seconds: loading the portal's layers**, once per run whatever the size.
- **About half, 27 seconds: the rules**, record by record, and writing the JSON. Each record takes about 136 writes of a value through the schema check; no single one is slow, and the lookups are already remembered.

**The first part had a cheap fix, done:** DuckDB now hands each row over as JSON text and Python's own JSON reader builds the dictionaries. The values are the same (compared row by row on eleven datasets, 368,000 rows) and the documents of dr320 come out identical; reading takes 8 seconds in place of 22, and **the whole conversion 38 seconds in place of 53: 1,325 records a second**.

What is left is bound by the interpreter, which is what a compiled language removes. For work of this kind (strings, maps, small numbers) a port to Rust usually runs 10 to 50 times faster per core; **that factor is an expectation, not a measurement of this tool**.

What it would buy, by the arithmetic of the section above for the 62 million records: the conversion goes from about 2.5 hours (8 processes, before the fix above) to minutes. The rest stays: 7.5 hours of loading into Solr in one stream, the sampling (1.6 hours in la-pipelines), the calls to the names and sensitive data services, and the duplicates step, which was not run on more than 55,909 records. **The conversion is not the longest part of a full run**, so a rewrite would shorten the run by a quarter at most.

- **Python, cheaper things first:** several streams into Solr (the longest part, not measured yet), the looked-up points and names kept on disk and shared by the processes, and the datasets converted side by side, which already scales to 8 processes. Days of work.
- **Rust:** possible. Reading Parquet, HTTP and JSON are well served there. The cost is writing again the 2,000 lines that hold the rules (of 5,300 in all) and keeping them equal to la-pipelines': the rules still move (one new resource, dr650, changed three of them today), and every change would then be made in a language fewer people in the Living Atlas community read. A middle way for later: only the reader and the rules in Rust, called from Python.
- **Rattle** (github.com/anthropics/rattle): no. It is a research preview that its authors say is not maintained and not for production; it builds only for x86-64 Linux and has no package registry. Its standard library follows Rust's (files, sockets, threads, collections; read from the list of its files, not tried), so Parquet, HTTP, TLS and JSON would have to be written, or called as C without its guarantees. Its aim is proving programs correct, with binaries "competitive with LLVM O3": the speed of Rust, not more. And what there would be to prove here, that the rules equal la-pipelines', has no written specification to prove against: it is checked by comparing indexes.

**Recommendation:** no rewrite now. Load Solr in several streams, build the whole collection once and time each part; if the conversion is then what holds the run back, and the rules have stopped moving, port the reader and the rules to Rust.

### Telling the differences with the tools the node already has

- la-toolkit's "Compare Data" page has "Solr indexes comparative": two Solr collections side by side, by data resource, institution, species, hub and layer. It asks each of two Solr hosts for the totals by `dataResourceUid`, and for the values of the species name, institution, hub and layer fields, and lists what differs (read in `_compareSolrIndexes`; not run). A collection built by this tool can be compared there with the one built by la-pipelines if it is in a Solr that la-toolkit reaches and uses the same data resource uids.
- Jenkins has `Validation-report` and `Update-collection-alias`, the step that puts a new collection in service. A collection built here would go in through it, after the comparison. Neither of the two Jenkins servers has a job that compares indexes: that is in la-toolkit.
- `parity` (this tool) compares record by record through biocache-service, and says why a field differs. It complements the counts of la-toolkit.
- Writing a collection into the node's Solr is a write to production infrastructure: not done, and `load` refuses a Solr that is not local unless told otherwise.

## Left out on purpose

Sending images to the image-service (the ones already there are found with `--images`), and outliers for a portal that has expert distributions or runs the jackknife. A portal that needs them can run those la-pipelines steps, or its own tools, after this one. This is listed in the README too.

`multimedia` is written only for the media the image-service holds, although `occurrence` has `mediaType`: without `imageID`s the portal would show broken thumbnails.

## Alternatives considered

| Option | Why not |
|---|---|
| Rebuild la-pipelines' seven Avro records from the Parquet and reuse its `IndexRecordToSolrPipeline` | It keeps Spark, Beam and HDFS-style folders in the picture, which is most of what running la-pipelines costs. It stays the fallback if exact equality with la-pipelines is ever required. |
| Make biocache-service read Parquet | A rewrite of its query layer. |

## What would make this simpler on GBIF's side

1. Let a node add its own checklist to the ones GBIF matches against, and keep the taxon's identifier in that checklist. The format already has one set of columns per checklist.
2. A list of the gbifIDs deleted and changed in each attempt, and a written promise that gbifID is stable. Today a reload replaces the whole data resource.
3. A multimedia table with a stable identifier and the licence of each item.
4. Slices by the country where the record occurs, for every dataset and not only the very large ones: that is what a national portal repatriates.
5. Dataset metadata next to the Parquet, so the collectory can create the data resource without calling the registry.

## Next steps

1. **The repatriated resource** (22.5 million records, a third of the index): convert the 6 slices of Spain and the 164 whole exports with `--country ES`, with the ids of its identifier files by gbifID, and compare. To decide first: what to do with the 1,838 small datasets the bucket does not have (ask GBIF for them, or leave them to la-pipelines), and that eBird alone would bring 35 million records where production has 16.9 million. The figures are in "A run of the whole index".
2. **Duplicates of the whole index:** `cluster` ran over the 587 files of that run and its totals are near production's; what is left is a second send with `--clusters` and the duplicate fields compared with production's record by record. That is where the pairs between two resources and the groups of 50 candidates get checked.
3. **Sampling for the whole index** (`--sampling`): 58 layer fields of every record with coordinates. It starts jobs in the portal's spatial service, so it needs a time agreed with who runs it.
4. **The same names index on both sides.** The names service answers differently today than when production was indexed (no `Fishes` or `Reptiles` group, other subgroups, 628,000 records with another match type). Until production is indexed again, or the tool is given the index production used, those fields cannot be compared.
5. Compare the trial collection with production in la-toolkit's "Solr indexes comparative", which looks at every field.
6. The records of sampling-event datasets that keep a continent with coordinates (10,609 in the node): find out why.
7. Small things the run left: `MULTIMEDIA_URI_INVALID` and `MULTIMEDIA_DATE_INVALID` (801 records), `RECORDED_DATE_INVALID` in five small resources (about 190), GBIF's issues of geological time (134).
8. Keep the looked-up and sampled points on disk between runs, as the names service's answers already are (`--names-cache`).
9. For who looks after the node, found on the way: the sensitive list has an item resolved to the wrong species (a common one of its genus); production's sensitive records of September 2026 have no day, month or `eventDate`, while the sensitive data service's rules keep dates today; three resources publish `EBD-CSIC` where the collectory maps `EBD_CSIC` (34,251 records without collection); and the vocabulary files la-pipelines reads are of 2022.
