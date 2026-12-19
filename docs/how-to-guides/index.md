# How-to guides

This part of the project documentation focuses on a **problem-oriented** approach.
We'll go over how to solve common tasks.

## Reading data

Reading public, published data needs no credentials.

- [Finding volumes and books](find_volumes_and_books.py) searches the catalogue,
  filters it, and lists every book in a volume.
- [Reading a published book](read_a_book.py) addresses a book, pins an edition,
  explores an entry before downloading it, and trims a query on the server.
- [Converting and plotting](convert_and_plot.py) covers the pandas, Polars, PyArrow and `ScmRun`
  converters, the verified content cache, and getting a chart on screen.
- [Reading asynchronously](read_asynchronously.py) calls the SDK from async code with `asyncio.to_thread`,
  fetches several books at once, and shares one client in a service.

## Producing data

Start with [a feedstock](../feedstock.md) for a recipe and build you can run offline.
Follow [the review guide](../review.md) to check a corrected value.


Producing splits into two halves.
Recording captures what would be published into a local bundle, so it needs no credentials.
Replay performs the writes and needs `bookshelf:write`, so run `bookshelf auth login` first.

Both guides record, and both show the replay step without running it.

- [Publishing a book](publish_a_book.py) frames a book, registers a derived resource with its lineage,
  and reads the recorded manifest back before anything is written.
- [Cataloguing external data](catalogue_external_data.py) covers pointers to data the platform does not
  store, batch registration, partial failure, and deduplication.
