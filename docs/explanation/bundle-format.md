# The bundle format

A bundle is a directory holding a set of scientific outputs
together with a description of the run that produced them.
It is self-contained and does not require credentials or network access.

A project that keeps its own outputs on its own disk can write a bundle
and get a reviewable, diffable, content-addressed record of what was produced and what it came from.
Generally these bundles are then published to the Bookshelf platform,
but they could also be shared via other means.

This page specifies what is written to disk.
It is written so that an implementation in another language can produce and read bundles
without reading the Python that implements this one.

The format in force is manifest schema version **3.12**.

## Bundle directory

```text
bundle/
  manifest.lock
  resources/
    7198966a1a10c93fe40255d2c8e49b750e2cc7d3c9f56e4d06ac7e595e9afaa0.parquet
```

- `manifest.lock` is a YAML document that describes the bundle and its contents.
- `resources/` holds the bytes of every **managed** resource, keyed on content.

The filenames of the resources are derived from their hash and type:

- Take the recorded `hash`, which is always `sha256:` followed by exactly 64 lowercase hex characters.
- Drop the `sha256:` prefix.
  The 64 hex characters are the file's stem.
- The extension is `parquet` when the resource `type` is `timeseries` or `tabular`,
  `png` when it is `figure`, and `bin` otherwise.
  A figure's master is always a png, so it is stored as `.png`.

A `figure` may also carry an svg companion, a vector drawing of the same figure.
Its bytes live at `resources/<hex>.svg`, where the stem is the 64 hex characters of the record's `svg_hash`.
The companion is keyed on its own content, so it sits beside the png master rather than replacing it.

So a `timeseries` resource with hash `sha256:7198...faa0` is stored at
`resources/7198...faa0.parquet`.

The directory is content addressed,
so two resources with identical bytes and the same extension share one file.
The `manifest.lock` shall not refer to any files outside of the `resources/` directory,
in order to make the bundle portable.
Readers should ignore additional resources not included in the manifest.

## The manifest

`manifest.lock` is a mapping with five keys at the top level.

| Field            | Required                      | Meaning                                             |
| ---------------- | ----------------------------- | --------------------------------------------------- |
| `schema_version` | always written                | the manifest schema this bundle was written against |
| `writer`         | optional                      | the library versions that wrote the resource bytes  |
| `resources`      | optional, defaults to `[]`    | one record per registered resource                  |
| `activity`       | optional                      | a description of the run that produced the outputs  |
| `book`           | optional                      | the pre-edition framing of a book to publish        |

A bundle carrying only `resources` is valid.
Each of `writer`, `activity` and `book` is additive.

### The writer header

`writer` records the versions of the libraries that produced the bytes under `resources/`.
It carries one field.

| Field     | Required | Type   | Meaning                                    |
| --------- | -------- | ------ | ------------------------------------------ |
| `pyarrow` | optional | string | the pyarrow that wrote the parquet bytes   |

Parquet output is not stable across pyarrow versions,
so the same frame written by two pyarrow versions has two content hashes.
Recording the version makes that difference explain itself
rather than surfacing as an unattributed change in the recorded hashes.
A bundle below schema major 3 is refused on read anyway.

### A resource record

Every entry in `resources` has these fields.

| Field          | Required     | Type                        | Default   | Meaning                                                                      |
| -------------- | ------------ | --------------------------- | --------- | ---------------------------------------------------------------------------- |
| `name`         | required     | string                      |           | the bundle-local name this resource is addressed by                          |
| `hash`         | required     | `sha256:<64 lowercase hex>` |           | the content hash, and the replay idempotency key                             |
| `type`         | required     | string                      |           | what sort of resource this is, see below                                     |
| `kind`         | optional     | `managed` or `pointer`      | `managed` | which of the two variants this record is                                     |
| `format`       | optional     | string                      | absent    | the declared storage format, absent when it is not known                     |
| `visibility`   | optional     | `hidden`, `org` or `public` | `hidden`  | the tier this resource records as                                            |
| `tags`         | optional     | list of strings             | `[]`      | free-form labels                                                             |
| `description`  | optional     | string                      | absent    | what this resource holds                                                     |
| `authors`      | optional     | list of author mappings     | absent    | who made this resource                                                       |
| `doi`          | optional     | string                      | absent    | the DOI for this resource                                                    |
| `citation`     | optional     | string                      | absent    | the citation to use for this resource                                        |
| `license`      | optional     | string                      | absent    | the terms this resource is under                                             |
| `license_url`  | optional     | string                      | absent    | the full licence text for those terms                                        |
| `caption`      | figure only  | string                      | absent    | what the figure shows, at most 500 characters                                |
| `alt_text`     | figure only  | string                      | absent    | the figure described for a reader who cannot see it, at most 1000 characters |
| `metadata`     | optional     | mapping                     | `{}`      | free-form metadata                                                           |
| `size`         | managed only | integer                     | absent    | the byte length of the stored bytes                                          |
| `external_uri` | pointer only | string                      | absent    | the external target                                                          |
| `generated`    | optional     | boolean                     | `false`   | whether an activity produced this resource                                   |
| `used`         | optional     | list of names               | `[]`      | what this resource was derived from                                          |
| `used_digests` | optional     | list of digests             | `[]`      | inputs it was derived from that the bundle does not carry                    |
| `used_entries` | optional     | list of coordinates         | `[]`      | published book entries it was derived from                                   |
| `svg_hash`     | figure only  | string                      | absent    | the `sha256:<hex>` of the svg companion at `resources/<hex>.svg`             |
| `role`         | optional     | `plan`                      | absent    | `plan` when this is the plan the activity followed                           |

`name` is local to the bundle that registers it, and it carries no hierarchy.
It matches `^[a-z0-9][a-z0-9._-]{0,199}$`, it is unique within the manifest,
and it is the name the platform registers the resource under.
A resource that a book entry names takes that name inside the book too.

The `type` values currently in use are:

- `timeseries`
- `tabular`
- `geospatial`
- `document`
- `binary`
- `figure`
- `gridded`

The field is a plain string and the set is not closed,
so a reader must carry a type it does not recognise rather than refuse the bundle.
Only `timeseries`, `tabular` and `figure` change how a byte file is named.

`caption` and `alt_text` belong to a `figure` alone, and the platform refuses them on any other type.
A `figure` whose `visibility` is `public` must record an `alt_text`,
because the website is public and a reader who cannot see the picture still needs to know what it shows.

`svg_hash` belongs to a `managed` `figure` alone.
It is written when the producer handed over a matplotlib figure,
so the recorder could draw a vector beside the png master.
A figure supplied as png bytes records none, and the figure is complete without one.
The platform serves the companion as the figure's vector format,
and it keeps the first companion bound to a given master.

The server decides:
a registration aliases onto a resource your organisation already holds with the same bytes,
unless a bundle pins its tracking id.
A manifest older than 3.10 may record a `dedupe` field, and a reader drops it.

### `managed` versus `pointer`

`kind` is the discriminator between the two variants.
This allows referencing files that are stored elsewhere.

- `managed` means the bytes belong to the bundle.
  The record carries `size`, and `resources/<hex>.<ext>` holds bytes that hash to `hash`.
- `pointer` means the bytes stay where they are.
  The record carries `external_uri` and no `size`, and there is no byte file.
  A pointer says "this resource exists at that URI, and nothing may re-host it".

A reader must branch on `kind` and never infer the variant from a missing field.

A pointer still carries a `hash`, so lineage and identity work the same for both variants.
When the producer knows the external content's digest, it records it.
When it does not, the hash is synthesised so that a hashless pointer still has a stable identity:

- Build the mapping `{"type": <type>, "locations": [["external", <external_uri>]]}`.
  The name is deliberately not part of the seed,
  so the same external pointer collides on the same canonical resource
  no matter what the producer named it.
- Serialise it as JSON with sorted keys and `,` and `:` separators and no whitespace.
- The hash is `sha256:` followed by the hex digest of those UTF-8 bytes.

Every implementation must synthesise it the same way, because the identity of the pointer depends on it.

### Lineage

Lineage is expressed on the resource records, not as a separate graph.

- `generated: true` marks a resource as an output of the recorded activity.
- `used` lists what that output was derived from.

`used` names the resources an output was derived from:

```yaml
used:
  - upstream-emissions
```

Each name must belong to a resource recorded **earlier** in the same `resources` list,
so an input is always registered before whatever consumes it.
A name the manifest does not carry is invalid.
The server resolves each name against the resources of that same replay and nothing else,
so the same bundle always resolves to the same inputs however often it is replayed.

Order is therefore part of the format rather than an accident of how the bundle was written.

`used_digests` cites the inputs the bundle does not carry, by the bytes they hold:

```yaml
used_digests:
  - sha256:0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c4b5a69788796a5b4c3d2e1f0
```

This is how a book built from an uploaded file cites the upload.
Such an input is already on the platform and belongs to no book,
so the bundle records nothing for it and it has no name for `used` to carry.
Each digest is canonical `sha256:<hex>`.
This resource must exist and be accessible by the publisher.

`used_entries` cites the entries of published books an output was derived from, by coordinate:

```yaml
used_entries:
  - bookshelf://primap-hist/v2.7_e002/by_country
```

This is how a book built on another book cites what it read.
Each coordinate is `bookshelf://<volume>/<version>_e<edition>/<entry>`,
with the edition and the entry stated,
so it names the bytes the build read rather than whatever edition is newest at replay.
The platform resolves each coordinate under the publisher's read access,
and records the edge even when the cited book belongs to another organisation.
A reader older than 3.11 drops the field and replays the output with no lineage to those entries.

Inputs accumulate within a run.
A resource records the inputs known at the moment it was registered,
so a later output can cite more than an earlier one and never rewrites what the earlier one recorded.

`role: plan` marks the plan the activity followed, such as a method card:

```yaml
- name: method-card
  type: document
  role: plan
```

A plan is neither `generated` nor derived from anything,
so it records no `used`, `used_digests` or `used_entries`.
It needs an `activity`, and outputs never name it in `used`.
The platform links it instead to every generated resource of the activity,
with a `used` edge carrying `role: plan`, which is PROV-O `prov:hadPlan`.
A reader older than 3.7 drops the field and replays the plan as an ordinary input with no lineage.

### The activity envelope

The optional `activity` describes the run that produced the bundle.

| Field         | Required                   | Meaning                                                        |
| ------------- | -------------------------- | -------------------------------------------------------------- |
| `activity_id` | required                   | UUID derived from the four fields below, stable across replays |
| `kind`        | required                   | what sort of run this was, for instance `build`                |
| `code_ref`    | required                   | the code that ran, conventionally `<git remote>@<sha>`         |
| `config_hash` | required                   | a `sha256:<hex>` digest identifying the run's configuration    |
| `parameters`  | optional, defaults to `{}` | the parameters the run was given                               |
| `runner`      | optional                   | what executed the run                                          |

`activity_id` is a UUID5 over `kind`, `code_ref`, `config_hash` and `parameters`.
It names what the activity is rather than when it ran, so recording the same build twice yields one id.
`runner` is left out, because the same build on a laptop and on CI is the same activity.

`config_hash` is what says two runs were configured the same way.
A producer that has a better digest records it, and leaves `activity_id` derived.
Otherwise it is the digest of the canonical JSON of `parameters`.
Validation refuses an envelope whose `config_hash` is not that digest and whose `activity_id` is not derived,
because nothing then vouches for either.

A bundle records **one** activity.
Recording a second envelope that differs in any field is an error.
Recording an identical one again is not.

The envelope carries no start or end time and no duration.
Nothing in a bundle is a timestamp (see [Determinism](#determinism)).

### The book framing

`book` frames a book to draft and publish.
This field is specific to the Bookshelf and is optional.

| Field              | Required | Default  | Meaning                                                                           |
| ------------------ | -------- | -------- | --------------------------------------------------------------------------------- |
| `volume`           | required |          | the volume the book belongs to, referenced by name and never created by a bundle  |
| `version`          | required |          | the consumer-facing data version                                                  |
| `visibility`       | optional | `hidden` | the tier of the book                                                              |
| `license`          | optional | absent   | the SPDX licence                                                                  |
| `authors`          | optional | `[]`     | who made this version's data, sent on the replay                                  |
| `discovery`        | optional | absent   | the editorial metadata baked onto this book, keyed by the recipe's field names    |
| `description`      | optional | absent   | free prose                                                                        |
| `metadata`         | optional | absent   | free-form metadata                                                                |
| `entries`          | optional | `[]`     | the book's membership                                                             |
| `published`        | optional | `false`  | whether the book should be published, or left a draft                             |
| `processing`       | required |          | the `[code_ref, config_hash]` pairs of the runs that generated the book's members |
| `volume_discovery` | optional | absent   | the volume facts the recipe states, applied to the volume on replay               |

`discovery` and `authors` hold values the recipe has already resolved,
so the bundle records what will be published rather than what was declared.
Replay sends both,
which is how each book keeps its own copy of what was true when it was published.
Neither enters the seal the server computes.

`volume_discovery` is keyed as the platform's volume discovery profile keys it.
Replay sends it as a patch to the volume before the book, and only when it states something.
A fact it leaves out keeps the value the volume already holds.

`metadata` is sent only when the build states it.
Absent keeps the metadata a converging edition already holds, and `{}` sets it to empty.
A reader treats `metadata: {}` in a manifest older than 3.12 as absent,
because those writers recorded `{}` whether or not the build stated any.
It is not part of the seal, so a replay that converges on an existing edition still applies it.
The facts are those of the recipe when the bundle was recorded,
so replaying an old bundle puts its older facts back on the volume.
Re-record from the current recipe instead.
A reader older than 3.9 drops the field and leaves the volume alone.

`processing` is provenance, and it is not part of the seal.
It answers "which code produced this", and nothing more.
When stated, it holds the activity's `[code_ref, config_hash]`, or is empty for a bundle with no activity.
A rebuild whose code changed but whose data did not converges on the existing edition.
It is recorded so `bookshelf validate` reads as a complete account of the build.

Each entry in `entries` carries the membership and its own optional column descriptions:

| Field             | Required | Default | Meaning                                                                |
| ----------------- | -------- | ------- | ---------------------------------------------------------------------- |
| `name`            | required |         | a resource recorded in this same manifest, or a placement's entry name |
| `data_dictionary` | optional | absent  | column-level descriptions that apply to this entry                     |
| `tracking_id`     | optional | absent  | a resource the platform holds, placed as this entry                    |
| `source`          | optional | absent  | the `bookshelf://` reference the placement came through                |

An absent `data_dictionary` leaves the entry's existing dictionary unchanged on replay.
An empty list explicitly clears it,
which is the declaration used for notebooks and rendered pages.

An entry must name a resource recorded in the same manifest,
which is what keeps a bundle self-contained.
The entry's name is the resource's name, and it is unique within a book,
because the platform registers a replayed resource under the name its entry takes.
A writer enforces both when it appends an entry, and validation checks both again.

An entry with a `tracking_id` is a placement.
It puts a resource the platform already holds in the book without copying its bytes:

```yaml
entries:
- name: approved-method
  source: bookshelf://method/v2.0_e003/hazard-method
  tracking_id: 0193f0f3-0000-7000-8000-000000000001
```

A placement's `name` is only the entry's name,
so it may differ from the name the resource was registered under.
It must not name a resource recorded in the manifest, and no resource is placed twice in one book.
The publishing organisation must own the placed resource.
A placement is membership alone.
It adds nothing to any resource's `used` or `used_digests`.
`source` is for a reviewer and never travels on replay.
A reader older than 3.8 drops both fields and refuses the entry, because it names no recorded resource.

## Determinism

The manifest is written deterministically.
The same content produces byte-identical output on any machine, on any run.

- Every mapping is sorted by key, recursively.
  List order is preserved as recorded.
- Fields with no value are omitted rather than written as null.
- Newlines are LF, and the encoding is UTF-8, whatever the platform.
- Strings are written on one line, up to a bound of 10000 characters.
- Nothing is a timestamp, a hostname, a path from the producing machine, or a random id minted at write time.

This is what makes a bundle reviewable.
Re-running a build that produced the same outputs produces the same manifest,
so a diff shows what actually changed rather than the noise of a fresh run.
It also means a bundle can be committed to a repository and reviewed in a pull request
before anything is published anywhere.

## Versioning

`schema_version` is `<major>.<minor>`.
A reader models one major version, and this specification describes major 3.

- A **newer minor** loads.
  Minor changes are additive, and a reader ignores fields it does not model.
  An older reader therefore reads a newer bundle by dropping what it cannot understand.
  3.10 is the one exception so far.
  It removed `dedupe`, so a reader older than 3.10 refuses a 3.10 resource that pins a `tracking_id`.
  A writer therefore stamps the current version on an older manifest it rewrites.
- A **newer major** is refused.
  A reader must raise rather than interpret it,
  because a major change means a field it does model may now mean something else.
  Reading it anyway would silently drop meaning.
- An **older major** is refused.
- A `schema_version` that is not a string, or whose major part is not an integer, is refused.
- An absent `schema_version` is read as the current version.

Tolerance is one-directional by design.

## Validation

These are the rules an implementation checks to decide that a bundle is a **replayable published book**.
A replayable book contains all the required information to later be streamed to the Bookshelf API.

1. The manifest records a `book`.
   A manifest at this major or an older minor has no key the schema does not define,
   so a misspelt field such as `visiblity` fails rather than falling back to its default.
2. That book has `published: true`.
3. That book has at least one entry.
4. The book's `volume` is 1 to 100 ASCII letters, digits, `_` or `-`, and is not `latest`.
   Its `version` is at most 50 characters, opens on a letter or digit,
   and otherwise uses only ASCII letters, digits, `.`, `_`, `+` or `-`.
5. Every resource `name` is unique, and so is every entry `name`.
6. Every entry's `name` matches a resource recorded in the same manifest,
   except a placement, whose `name` must match none.
   No two placements share a `tracking_id`.
7. The book states `processing`, and it matches the activity,
   and the activity's `config_hash` is the digest of its `parameters` unless its `activity_id` is derived.
8. Every resource with `type: figure` and `visibility: public` records a nonblank `alt_text`.
   The platform refuses a public figure without one,
   so a replay would fail only after every byte had uploaded.
9. The volume, book and resource catalogue fields meet the platform's contract.
   For example, `bookshelf validate` rejects a book or resource `citation` over 2000 characters,
   a figure `caption` over 500 or an `alt_text` over 1000.
10. Every resource with `kind: pointer` names an `https` URL with a public host,
    reading a numeric host in any form a resolver accepts (such as `127.1` or `0x7f000001`)
    and `localhost` as the address they reach,
    or a `<scheme>://<form>/<name>[@<pin>]` address in a scheme the platform cannot open.
    It has no byte file under `resources/`, unless a managed resource shares its hash.
11. Every resource with `kind: managed` records a `size`,
    and has a regular byte file that resolves inside the bundle,
    those bytes hash to the recorded `hash`, and their length is the recorded `size`.
    A resource whose `hash` is not canonical fails here, because it names no byte file.
12. Every resource recording an `svg_hash` has `type: figure`,
    and `resources/<hex>.svg` resolves inside the bundle and holds bytes that hash to it.

Rules 11 and 12 re-hash rather than trusting the manifest.
A bundle edited between being recorded and being used is refused,
so what is published is what the reviewer saw.

A bundle that fails any of these is still a bundle.
A resources-only bundle, or one whose book is a draft, is a perfectly valid artefact.
It is just not a replayable published book,
so a consumer that is about to publish refuses it and says which rule failed.

Pointers are not fetched during validation.
Nothing checks that an `external_uri` resolves, and nothing verifies an external digest.
A pointer is a claim about somewhere else,
and validating it would need the network that the format is designed to avoid.

## What a bundle does not carry

- **The edition.**
  A bundle is pre-edition.
  The identity of a published edition is assigned by the server when the bundle is replayed,
  and it is the Nth reprocessing of that `(volume, version)` and nothing more.
  An offline consumer must not synthesise an edition or treat `version` as one.
  What identifies a generation of processing is the activity's `code_ref` and `config_hash`.
- **A seal.**
  The server computes the seal from the replay request alone,
  which is what makes two replays of one bundle converge on one edition.
  The client neither stores nor computes it.
- **Tracking ids.**
  The platform owns the mapping from a bundle-local name to the resource it registered,
  so nothing in a bundle names a row on a server.
- **Timestamps and machine state.**
  See [Determinism](#determinism).
- **The volume.**
  A bundle references a volume by name and never creates one.
  It may update the facts `volume_discovery` states, but the volume must already exist.
- **Anything about a server.**
  No URLs, no organisation, no credentials, no account.
  A bundle names its content and its provenance, and nothing about where it might end up.

## A worked example

A complete bundle with one pointer, one managed resource derived from it,
an activity envelope and book framing.

```text
bundle/
  manifest.lock
  resources/
    7198966a1a10c93fe40255d2c8e49b750e2cc7d3c9f56e4d06ac7e595e9afaa0.parquet
```

```yaml
activity:
  activity_id: 0197a000-0000-7000-8000-00000000a001
  code_ref: git@github.com:example/example-emissions@0f7c1e2
  config_hash: sha256:2078d1b688f90612b09a8b97cf0ef12c6f5e915ebe8f7bf252a82b76a321e5c2
  kind: build
  parameters:
    upstream_version: v1.0.0
  runner: python-3.13
book:
  authors:
  - email: ada@example.com
    name: Ada Lovelace
  description: A worked example bundle.
  entries:
  - name: upstream-emissions
  - data_dictionary:
    - name: region
      role: dimension
      type: string
    name: emissions-co2
  license: CC-BY-4.0
  processing:
  - - https://github.com/example/feedstock@1f0c9a2
    - sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a
  published: true
  version: v1.0.0
  visibility: public
  volume: example-emissions
resources:
- external_uri: https://example.org/upstream/emissions-v1.0.0.csv
  generated: false
  hash: sha256:c6dd00dc24e5ddcf21081c662e8264bbc0cf7d10986181f961545eaef0e4051c
  kind: pointer
  metadata: {}
  name: upstream-emissions
  tags: []
  type: tabular
  used: []
  visibility: public
- format: parquet
  generated: true
  hash: sha256:7198966a1a10c93fe40255d2c8e49b750e2cc7d3c9f56e4d06ac7e595e9afaa0
  kind: managed
  metadata: {}
  name: emissions-co2
  size: 1396
  tags: []
  type: timeseries
  used:
  - upstream-emissions
  visibility: public
schema_version: '3.12'
writer:
  pyarrow: 23.0.0
```

Reading it back:

- The pointer carries no bytes and no `size`, so `resources/` holds one file, not two.
- Its hash was synthesised from its type and URI,
  because the producer did not know the upstream digest.
- The managed resource cites the pointer by name, which is the lineage edge,
  and the pointer is recorded before it, which is what makes that citation legal.
- The book publishes both under the names their resources carry, and carries no edition.

## For a Python reader

`bookshelf.publisher.bundle` implements this format.
`Bundle.read`, `Bundle.validate` and `Bundle.read_validated` load and check a bundle directory,
and the `Bundle*` models mirror the manifest structure field for field.
`bookshelf.publisher.recording` writes bundles from a producer run,
and `bookshelf.publisher.replay` sends one to the platform.
