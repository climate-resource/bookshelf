# Move a producer to recorded builds

Keep a published example and its exact edition as your comparison baseline.
The platform migrated existing S3 books. Check the [reader migration](migrating.md) and verify the baseline before rebuilding.
Avoid republishing history just to move storage.

1. Replace the separate `bookshelf-producer` dependency with `bookshelf[publish]` in a branch.
2. Split the flat recipe into `volume` for persistent identity, `defaults` for shared facts, `build.notebook` for the script and one item in `books` per version.
3. Replace `logical_key` with `name` when registering a resource.
   For a local dataframe, use `book.write("observations", rows, used=[raw])`.
   For existing tracked resources, use `book.add(resource)` on the draft, keeping the published entry names stable.
4. Replace in-script uploads with a recorded build and a separate review and replay step.
   Follow [the worked feedstock](feedstock.md).
5. Compare the recorded output with the baseline by entry name, schema, units, row count and selected values.
   Run the preview before retiring the old job. Disable the old publisher before merging.
   If validation fails, keep the old job and investigate the difference.
