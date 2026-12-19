# Publish from a feedstock

A feedstock keeps the recipe and the build that generates the data together.
Start with a disposable copy of [the checked-in example](https://github.com/climate-resource/bookshelf/tree/main/examples/checked-in-data).
Work in a Git checkout with an origin remote and at least one commit.
Use the matching SDK release and install the publishing extra with `uv add "bookshelf[publish]"`.
Work in the copy, alongside `inputs/raw.csv`.

## Describe one release

Choose a unique volume name in your authorised test organisation.
Keep example data restricted and check permission to redistribute before publishing.
The [recipe reference](explanation/recipe-format.md) explains inheritance.

```yaml
volume:
  name: replace-with-your-test-volume
defaults:
  title: Example regional observations
  publisher: Example team
build:
  notebook: build.py
books:
  - version: v1.0.0
    visibility: org
    license: CC-BY-4.0
    description: Synthetic observations for testing.
    authors:
      - name: Example team
    resources:
      raw:
        type: tabular
        path: inputs/raw.csv
```

Save as `bookshelf.yaml`.
Use this `build.py` to keep the rows and their units intact.

```python
import pandas as pd
import bookshelf

build, book = bookshelf.setup()
raw = build.use("raw")
rows = pd.read_csv(raw.path)
book.write("observations", rows, type="tabular", used=[raw])
book.publish()
```

During recording, the final line records the intent to publish.
The input in `used` gives the output its lineage.

## Record and inspect

```bash
bookshelf record --book v1.0.0 --bundle candidate
bookshelf validate candidate
bookshelf publish candidate --dry-run
```

Expect validation to succeed before continuing.
Inspect the recorded manifest, entry names, source hashes and visibility.
A dry run does not assign an edition.

## Check the destination

Publishing a bundle requires an existing volume.
Set `BOOKSHELF_URL` to your test deployment, sign in and run `bookshelf auth whoami`.
Replace `TEST_VOLUME` below with the exact name from `bookshelf.yaml`.
Run `bookshelf show TEST_VOLUME` and confirm the organisation before publishing.

If your administrator has already provisioned the volume, skip creation.
For a new volume, confirm the name is unused and the example licence applies.
The following command creates a volume on the server.
It requires write access, and deleting the volume later requires admin access.

```bash
bookshelf volume create TEST_VOLUME --licence CC-BY-4.0
bookshelf show TEST_VOLUME
```

For the Python equivalent, see [Publishing a book](how-to-guides/publish_a_book.py).

## Choose one publication path

**Linked repository.** Open a pull request.
Its workflow runs `bookshelf preview upload` with the bundle, repository, PR, commit, tree and run identifiers.
The job needs GitHub OIDC with `id-token: write`.
Review the platform’s preview comment, resolve failed checks and merge only after approval.
Check the publication result before telling readers it is available.

**Direct test publication.** Confirm you have permission to publish to the test volume.
Run `bookshelf publish candidate` once, then record the returned book address.
Check it with `bookshelf show` and have a reader verify the entry.

If a failed workflow left a draft, check its exact address and owner first.
Only then use `bookshelf discard VOLUME@VERSION_eNNN` with that draft’s address.
This deletes a draft, not the local bundle or a published release.

Next, [review a correction](review.md).
