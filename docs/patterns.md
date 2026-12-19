# Producer and service patterns

## Producing and curating data

Managed resources are produced only inside an activity.
The activity derives a stable config hash, records runtime provenance, materialises the object,
and sends explicit Usage and Generation lineage to the API.
Bare strings and UUIDs in `used=` are tracking ids.
Use `Used(name=...)` to resolve an input by the name another resource in the same request was given.
Pass `role="plan"` to `register` for the plan the activity followed, such as a method card.
A plan needs a `name`, takes no `used=`, and is linked to every output of the activity rather than derived from its inputs.

```python
from bookshelf import Bookshelf

with Bookshelf() as bs:
    source = bs.book("rcmip-emissions", "v5.1.0")["magicc"]
    with bs.activity(code_ref="github.com/example/model@abc123", config={"scenario": "ssp245"}) as activity:
        output = activity.register(
            transform(source.as_df()),
            type="timeseries",
            name="model/ssp245/output",
            used=[source],
        )

    draft = bs.draft_book("model-results", version="v1.0.0")
    draft.attach(output, name_in_book="ssp245")
    draft.publish()
```

`register_external()` is available on both `Bookshelf` and an activity.
The former catalogues an existing pointer.
The latter attributes an external output to the current run.
Book drafting, attachment, and publication remain separate editorial calls.

Use `activity.register_many()` with `RegisterItem` values for a batch.
An atomic batch over 1000 items raises before any upload begins.
A larger non atomic batch is split into requests of at most 1000 items.
If any item fails, the facade finishes every chunk and raises `PartialRegistrationError`.
The error retains indexed successful outcomes, usable committed resource handles,
and each failed index with its typed `ItemError`.
Index `-1` identifies a batch level lineage failure reported by the server.
The server decides:
a registration aliases onto a resource your organisation already holds with the same bytes,
unless a bundle pins its tracking id.
The first canonical resource keeps its name, even when later items supply a different one.
Returned producer handles expose `registration_status` and `registration_outcome`,
so callers can detect this `aliased` result.

A failed multipart PUT can leave an unfinished upload because the server has no abort endpoint.
Registration does not begin after that failure.
A retry reuses the content addressed upload path and safely resumes the workflow.

## Publishing a recorded bundle

`bookshelf record` runs a build file offline and writes a bundle,
and `bookshelf publish` replays that bundle to the platform.
`bookshelf.publisher.replay_bundle` does the same from Python.

A replay uploads the managed bytes,
then sends the whole bundle to `POST /v1/bundles/replay` as one transactional request.
The server registers the resources, mints the recorded activity's provenance edges,
drafts the book, attaches every entry and publishes it,
and rolls all of it back on a failure anywhere.

Every resource travels under its bundle-local name.
A resource that a book entry names takes that name inside the book,
and `used=` lineage cites the name of a resource recorded earlier in the same bundle.
An input the platform already holds is cited by its digest instead,
and an entry of a published book by its coordinate, pinned to the edition the build read.
The server computes the seal from the request,
so replaying the same bundle again converges on the one edition
and reports `converged` rather than minting a rival.

## Uploading a file that cannot be checked in

`bookshelf upload FILE --type TYPE` puts a file on the bookshelf as an input that belongs to no book,
and prints the `bookshelf://sha256/<hex>` URI a recipe declares it by.
`Bookshelf.register_file` does the same from Python,
and `Bookshelf.resource_by_hash` resolves the digest back into the resource.

The command leaves the file hidden, so it is readable by the uploading organisation alone.

## Credentials

`Bookshelf` authenticates through the credential providers in `bookshelf.auth`.
Each is an `httpx.Auth`, so one provider object can be shared between clients:

- `StaticToken`: a fixed bearer token, no refresh.
- `RefreshTokenExchange`: a WorkOS user access/refresh pair from `bookshelf auth login`.
  The refresh token rotates on each use and an `on_rotate` callback persists the new pair.
- `ClientCredentials`: an OAuth2 `client_credentials` machine credential.
  A refresh is a plain re-POST, there is nothing to persist.
- `ActionsOidcToken`: the running job's GitHub Actions OIDC token, minted for the read audience.
  It mints on first use and mints again once the API refuses the one it holds.

Refresh mechanics are shared: proactive refresh five minutes before expiry,
one refresh-and-replay after an unexpected 401 (a second 401 raises `AuthenticationError`),
and single-flight refresh behind one lock, so threads sharing a provider refresh once.
There is no background refresh task.
A token handed in with no known expiry is refreshed before first use,
because it may already be dead server-side.

When `auth=` is omitted, ambient credentials resolve in this order
(explicit beats ambient, machine beats human):

1. `$BOOKSHELF_TOKEN` as a static bearer
2. a GitHub Actions OIDC token, only when `$BOOKSHELF_AUTH=github-actions`
3. `$BOOKSHELF_CLIENT_ID` + `$BOOKSHELF_CLIENT_SECRET`, minted at `$BOOKSHELF_TOKEN_URL`
4. stored `bookshelf auth login` credentials
5. unauthenticated (public reads)

`auth=` also accepts a provider instance or a bare token string,
and an explicit `auth=None` stays unauthenticated.
`base_url` resolves as argument, then `$BOOKSHELF_URL`, then the production URL.

### Client lifecycle in an embedded service

The client is long-lived by design: token state lives in the provider
and each client pools connections.
Construct one client at startup, inject it as a dependency, and close it at shutdown.
In FastAPI that is a lifespan.
A plain `def` endpoint runs in FastAPI's thread pool, so it can call the client directly:

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from bookshelf import Bookshelf
from bookshelf.auth import ClientCredentials

@asynccontextmanager
async def lifespan(app: FastAPI):
    with Bookshelf(
        auth=ClientCredentials(client_id, client_secret, token_url=token_url),
    ) as bs:
        app.state.bookshelf = bs
        yield

app = FastAPI(lifespan=lifespan)

@app.get("/co2")
def co2(request: Request):
    bs: Bookshelf = request.app.state.bookshelf
    book = bs.book("rcmip-emissions", "v5.1.0", edition=2)
    frame = book["magicc"].as_long_df(filters={"variable": "Emissions|CO2"})
    return frame.to_dict(orient="records")
```

Do **not** open a client per request (`with Bookshelf(...)` inside a handler):
that churns the connection pool and discards the cached token on every call.
Context managers are optional.
Notebooks can construct a client plainly and never close it.
