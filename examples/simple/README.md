# `simple`

The smallest recipe.

This recipe has no `resources:` section. Instead, a dataframe is built from literals and written with `book.write`.

Record it on its own with:

```bash
bookshelf record examples/simple/build.py --recipe examples/simple/bookshelf.yaml --book v1.0.0 --bundle /tmp/simple
bookshelf validate /tmp/simple
```
