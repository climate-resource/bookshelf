# The recipe format

A feedstock's recipe sits alongside a build script,
and states the volume, what every book defaults to, the build,
and each book the feedstock can produce.
`bookshelf record --book` picks one of those books and records it.

The aim is to collect the metadata for the books in a single location.
This makes it easier to reason about and simplifies the build scripts.

The sections are named after the domain model,
so a recipe reads in the same words the platform uses: a volume holds books,
and a book holds resources.

## Example

Below is an example excerpt for PRIMAP-hist.

```yaml
volume:
  name: primap-hist
  maintainers:
    - name: Jared Lewis
      email: jared.lewis@climate-resource.com
  keywords: [ghg, national, emissions]
  update_cadence: annual
  # deprecated: true                       # the volume is no longer maintained
  # superseded_by: primap-hist-v3          # the slug that replaces it
  # deprecation_note: Replaced by v3.

defaults:                                  # what every book starts from
  title: PRIMAP-hist
  description: National greenhouse gas emissions.
  publisher: Potsdam Institute for Climate Impact Research
  homepage_url: https://www.pik-potsdam.de/paris-reality-check/primap-hist/
  methodology_url: https://essd.copernicus.org/articles/17/3873/2025/
  authors:
    - name: Gütschow, J.
    - name: Busch, D.
    - name: Pflüger, M.
      email: ...
  # visibility: hidden                     # optional, and hidden when it is left out
  resources:
    raw:
      type: tabular                        # the type does not move between books

build:
  notebook: build.py

books:
  - version: "v2.7"            # a quoted string, always, and unique across the books
    doi: 10.5281/zenodo.17090760
    release_date: 2025-08-22
    description: Adds 2023, revises the third-party gap filling.
    license: CC-BY
    visibility: public
    publisher: Climate Resource
    release_url: https://zenodo.org/records/17090760
    resources:
      raw:                     # type comes from defaults
        uri: https://zenodo.org/api/records/17090760/files/data.csv/content
        sha256: 77834f5f16197a463fe3df7e0eb3adda62a9e48355c9481926133986e35a9019
  - version: "v2.8_beta1"
    description: Adds 2025 data. Preview version of the data.
    license: Unreleased
    visibility: hidden
    resources:
      raw:                     # type comes from defaults
        uri: file:///../PRIMAP-hist_data/[...]
        sha256: "[...]"
```

### What lives where

A recipe declares only the resources a build reads.
The resources a build writes are named by `book.write`, and never appear here.

| Section               | Holds                                          | Changes per book?      |
| --------------------- | ---------------------------------------------- | ---------------------- |
| `build:`              | how it is built                                | no                     |
| `volume:`             | identity and search vocabulary                 | no                     |
| `defaults:`           | what every book starts from                    | overridable            |
| `books[]`             | one book, its terms and its resources          | yes                    |
| computed              | coverage, variables, units, frequency, edition | assigned by the server |

`volume.name` is the slug and cannot change.
Everything else in `volume:` can.

`keywords` is declared once because it doesn't change between books.
Letting it vary would make a filter return a different volume
depending on which edition happened to match.
Publishing applies `volume:` to the volume before the book is replayed.
Only the fields the recipe states are sent, so one it leaves out keeps whatever value the volume already has.
A field set to null counts as left out, so null never clears a volume fact.
An explicit empty list is stated, so `keywords: []` or `maintainers: []` does clear that list.

A book may override anything under `defaults:`.
The merge is field by field rather than section by section,
so stating one discovery field on a book keeps the rest of the defaults.
The fields sit flat at both levels, so `defaults:` and a book entry read the same way.
The effective value is resolved when the book is recorded and baked onto it,
which is why previous editions of the same upstream version may carry different metadata.

`visibility` is the tier the recorded book takes, and the default every resource it writes takes.
An embargo usually covers a whole feedstock, so it is stated once under `defaults:`,
and a book that lifts it says so.
Where neither states it the book is `hidden`.
That is why it is optional where `license` is required.

Nothing in the recipe describes the data itself.
`spatial_coverage`, `temporal_coverage`, `variables`, `units`, `scenarios` and `frequency`
are computed per resource by the platform and rolled up.
`edition`, `tracking_id` and the storage path are assigned by the server.

### Authors and maintainers

`volume.maintainers` are the people who run and maintain the feedstock.
They are not necessarily responsible for the production of the datasets.

`authors` credit whoever did the work of producing the data.
So a feedstock that reproduces somebody else's data names them as the authors,
and whoever runs the feedstock stays in `maintainers`.

### The discovery fields

Every field below is optional, and every one may be set under `defaults:`, on a book, or on both.
They sit flat at both levels, and where both set it, the book wins.

| Field               | Meaning                                                             |
| ------------------- | ------------------------------------------------------------------- |
| `title`             | The human readable name of the dataset.                             |
| `description`       | A summary of what the dataset covers, or what changed in this book. |
| `publisher`         | The organisation that published the data.                           |
| `publisher_url`     | The publisher's homepage.                                           |
| `authors`           | Who made the data, as a list of name, email, affiliation and orcid. |
| `citation`          | The citation to use, as the publisher states it.                    |
| `doi`               | The upstream DOI for this book.                                     |
| `release_date`      | The date upstream published it.                                     |
| `release_url`       | The page for this particular release.                               |
| `homepage_url`      | The dataset's landing page.                                         |
| `documentation_url` | Where the dataset is documented.                                    |
| `methodology_url`   | The paper or note describing how it was produced.                   |
| `repository_url`    | The code that produces the dataset upstream.                        |
| `license_url`       | The full licence text.                                              |
| `intended_uses`     | What the data is suitable for.                                      |
| `limitations`       | What it is not suitable for, and known caveats.                     |

### A resource's discovery fields

A book's `authors` are a claim about the book's data as a whole.
A book may still hold resources made by different people:
an input somebody else published, beside an output derived from it here.

A resource carries its own catalogue metadata, under `resources:`.

| Field         | Meaning                                                 |
| ------------- | ------------------------------------------------------- |
| `tags`        | Free-form tags for this resource.                       |
| `description` | What this resource holds.                               |
| `authors`     | Who made this resource, in the same shape a book takes. |
| `citation`    | The citation to use for this resource.                  |
| `doi`         | The DOI for this resource.                              |
| `license`     | The terms this resource is under.                       |
| `license_url` | The full licence text for those terms.                  |

Stating a field under `defaults:` still shares it across every book that names the resource.

A resource a build reads states these fields in the recipe, under `resources:`.
A resource a build writes passes the same fields to `book.write`,
because the recipe never names what a build writes.
The field names are the same either way.
The [`resource-attribution`](https://github.com/climate-resource/bookshelf/tree/main/examples/resource-attribution)
example declares one of each: an input credited to the team that published it,
and an output credited to whoever derived it.

## The rules

- **`books:` is a list, and every book states a quoted `version:`.**
  An unquoted `2.6` is a YAML float, and `2.70` would then collide with `2.7`.
  A version names one book, so two books claiming the same one are rejected.
- **Every book states its own `license`.**
  The terms a book is published under matter too much to be inferred,
  and a relicensed version is common enough that a default
  would let one go out under the wrong terms without anyone having written it down.
- **A book takes its `visibility` from itself, then from `defaults:`, then `hidden`.**
  So one book can be embargoed while the rest stay public,
  and a feedstock that is hidden as a whole says so once.
- **Books do not inherit from each other.**
  A book inherits from `defaults:` and from nowhere else.
  There is no `extends` and no carry-forward from the book before it,
  so a reader never has to walk backwards through the file.
- **Resources are optional.**
  A build that constructs its frame inline declares none.
- **A resource default is a template, not an addition.**
  A book that never names the resource does not get it,
  because a default that could add one would hide what a book reads from the book itself.
- **A book's location replaces the default's.**
  Stating `path:` or `uri:` on a book drops the default's `uri:`, `path:` and `sha256:`,
  so a default location never sits beside a book's and trips the one-location rule.
- **A resource has `uri:` or `path:`, and not both.**
  `uri:` is remote and carries the `sha256` the fetch is checked against.
  `path:` is a file beside the recipe, and its digest is computed when it is read.
  This is asked of the merged resource, so a default and a book may each hold half of it.
  A `uri:` resource is catalogued as a pointer, because the platform can fetch it again.
  A `path:` resource is re-hosted, because a repository path is no address the platform can resolve.
  Its `source_url` metadata links to the commit the file was read at.
  That metadata is optional.
  It is omitted when the file is uncommitted or has moved away from the commit,
  and when the repository states no origin, holds no commit, or sits on an unrecognised forge.
- **A `bookshelf://` uri states no `sha256` and no catalogue metadata.**
  The platform holds the resource already, so both come from it.
  Stating either is rejected rather than checked, because a recipe cannot know them in advance.
- **A resource always declares its `type`**, which is never inferred from the file extension.
  It is one of `tabular`, `timeseries`, `geospatial`, `document`, `binary`, `figure` or `gridded`,
  the same set the platform registers a resource under,
  so a recipe that loads cannot name a type registration would refuse.
  This is the field that usually belongs under `defaults:`, because it does not move between books.
  A `bookshelf://` resource may leave it out, because the platform already states it.
  Where it is stated it is checked, and a resource of another type is an error.
- **A resource inherits no discovery field from its book.**
  A book's authors are a claim about the book's data as a whole, not about any one resource in it.
  An undeclared field on a resource stays undeclared.
- **Unknown keys are an error at every level**, so a typo is never silently dropped.
- **Books are ordered by the recipe**, in the order the list states them.
  Each resolved book carries its position, so nothing has to parse a version string to sort.

### Building on a published book

A resource whose `uri:` uses the `bookshelf://` scheme names data the platform already holds:

```yaml
resources:
  primap:
    uri: bookshelf://primap-hist/v2.7_e002/by_country
```

The coordinate is `bookshelf://<volume>/<version>_e<edition>/<entry>`.

- Leave the entry off and the book must hold exactly one, unless `whole_book: true` is set.
  Otherwise the error names the entries it holds.
- Leave the edition off and the platform answers with the newest.
  A recipe that wants the same bytes every time states the edition.

Nothing is fetched from upstream and nothing new is catalogued.
The reference resolves to the existing resource,
so `build.use("primap")` hands back the tracking id the platform already assigned.

A recorded build cites it in `used=` by coordinate.
`used=[primap]` records `bookshelf://<volume>/<version>_e<edition>/<entry>` under `used_entries`,
pinned to the edition the build read even where the recipe left it off.
The platform resolves it under the publisher's read access,
so the cited book may belong to another organisation.
A recipe should still pin the edition, so a rebuild reads and cites the same bytes.

A recorded build can place a resource its own organisation holds in the book instead,
under a name of its own choosing.
Here `method` declares `uri: bookshelf://cra-method/v2.0_e003/hazard-method`:

```python
build.book.attach(build.use("method"), name_in_book="approved-method")
build.book.attach("bookshelf://cra-method/v2.0_e003/hazard-method", name_in_book="hazard-method")
```

A placement puts the existing resource in the book without copying its bytes.
The publishing organisation must own it, so a book from another organisation cannot be placed.
A bare tracking id is not checked until replay, where the platform refuses one it does not hold.
The name must not be one this build registers a resource under, and a resource is placed once per book.
A placement is membership alone and adds no lineage.
The bundle records the reference as the entry's `source`, and `bookshelf validate` lists every placement.

To resolve every entry of an edition, set `whole_book: true`:

```yaml
resources:
  spei:
    uri: bookshelf://cra-spei12/v1.2_e003
    whole_book: true
```

`build.use("spei")` returns a dictionary of `ResolvedResource` objects keyed by entry name:

```python
entries = build.use("spei")
for name, resource in entries.items():
    print(name, resource.tracking_id, resource.path)
```

Each entry's bytes are downloaded and verified through the consuming cache.
No resources are registered, and each result keeps the published tracking id.
Repeated calls reuse the resolved dictionary.
A one-entry book still returns a dictionary.
An empty book returns an empty dictionary.
The same restriction on recorded `used=` applies to these entries.

The flag defaults to `false` and requires a boolean value.
It can also be set under resource defaults and overridden per book.
When true, it requires a book URI without an entry, and cannot be used with a digest, HTTP URI or path.
An optional `type` must match every entry in the book.

### Building on a file that cannot be checked in

A dataset that is embargoed, or too large for the repository, is uploaded once and named by its digest:

```console
$ bookshelf upload data/scenario-data.xlsx --type tabular
bookshelf://sha256/9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
```

```yaml
resources:
  compass:
    uri: bookshelf://sha256/9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08
```

This creates a resource that isn't attached to a book,
but can be used as a resource and will appear on the provenance graph.
These files can only be accessed by an organisation member.

`used=[compass]` records the lineage back to the upload,
under the digest the recipe declares it by,
because the upload belongs to no book and so has no bundle-local name.

The preference is to use a publicly accessible pointer if possible.

## Versioning

The bookshelf uses a composite versioning format to support a variety of different use-cases.
This flexibility can also be a bit confusing as it can be interpreted in a few different ways.

### The version

This is the part of the version string that can be controlled.
The version should refer to the upstream release of a dataset if applicable.

### The edition

The edition is an auto-incrementing integer for each time a version is reprocessed.
The value is determined by the server which is why it isn't included in the recipe.
It advances when the data changes,
so the latest edition may differ between books and the exact value does not mean anything on its own.

Publishing an unchanged book is idempotent, resulting in an unchanged edition.

## The build script

With the recipe carrying the facts, the build file keeps only the processing:

```python
build = bookshelf.setup()             # the version comes from --book
raw = build.use("raw")                # fetched, verified against the declared sha256, registered

data = pd.read_csv(raw.path)
...
build.book.write("by_country", by_country, used=[raw])
build.book.write("by_region", by_region, used=[raw])
```

`setup` returns a `Build`, which provides the high-level functions to help build a book.
`build.use` resolves a resource the recipe declares.
`build.book` is the draft book, and its `write` registers a frame and attaches it in one call.
`build.bs` reaches the SDK underneath for anything the recipe does not cover.
For our simple feedstocks this will make it easier to understand,
while preserving the lower level functionality for more complex workflows.

## Open questions

- Volume metadata beyond `keywords` is meant to roll up into search.
  The mechanism is not designed yet.
- Does changing the discovery information trigger a new edition?
  It is pretty much free because we deduplicate data.
