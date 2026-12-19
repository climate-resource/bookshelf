# `simple`

The smallest recipe.

This recipe has not `resources:` instead a dataframe is built from literals and written with `book.write`.

Record it on its own from the root of the SDK checkout with:

<!-- docs-record-example -->
```bash
bookshelf record examples/simple/build.py --recipe examples/simple/bookshelf.yaml --book v1.0.0 --bundle build/simple-bundle
bookshelf validate build/simple-bundle
```

[The development guide](../../docs/development.md) covers the environment these commands need.
