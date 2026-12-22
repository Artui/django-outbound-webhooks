# django-outbound-webhooks

Outbound webhooks for Django: an endpoint registry that a customer writes to, bodies signed
to the Standard Webhooks specification, HTTP delivery that refuses private addresses, a
delivery log, replay and secret rotation.

It is one durable receiver on `django-domain-events`. Durability, delivery inside the firing
transaction, retry across deliveries, backoff, dead-lettering and replay are that package's.
When one of them is missing something, change it there: a workaround here defeats the design.

## Commands

- What CI checks, except the version matrix, the lowest declared versions, a release branch's
  version and the scan of the history for secrets:
  `make lint format-check test docs-build && uv run pre-commit run --all-files`
- One test file: `uv run pytest tests/delivery/test_send_webhook.py --no-cov`. Without
  `--no-cov` it fails the 100% coverage gate, which counts the whole package.
- After adding a body format: add its case to `tests/format_samples.py`, then
  `uv run scripts/generate-format-fixtures tests/fixtures/formats`, and commit the new file.

Style, layering, comment length and the like are checks, in `pyproject.toml` and
`.pre-commit-config.yaml`; their messages say what to do.

## Where code goes

- A subpackage is named for a concern (`signing/`, `endpoints/`, `formats/`), never for a kind
  of thing (`helpers/`, `common/`). The exception is `types/`, for value types. An exception
  class lives in the subpackage that raises it.
- The package root holds only `apps.py`, `checks.py`, `settings.py`, `version.py` and the
  re-exports. `checks.py` re-exports too: the check itself is in `formats/`.
- `delivery/` and `operations/` import each other, and `models/` does so with both `endpoints/`
  and `signing/`. The layers contract allows that inside those two groups and nowhere else.

## What the package root may import

Django imports the root while it is still loading apps, when no model can be imported yet.

- **A name whose module reaches a model is served lazily**: a row in `_LAZY_EXPORTS` in
  `__init__.py`, a line in the stub `__init__.pyi`, and its name in both `__all__`s. A plain
  import of one breaks importing the package, far from the line that did it.
  `tests/test_root_exports.py` holds the three together.
- **The event classes (`EndpointDisabled`, `EndpointFailing`, `EndpointRecovered`) are not
  re-exported.** `@event` reads the app registry when the class is defined. A receiver
  imports one from its own module.
- **Neither is a callable that Django writes into a migration**, from the root or from its
  subpackage: `validate_webhook_url`, `validate_signing_secret`, and any `default=` or
  `upload_to=` to come. Module and function share a name, so the re-export hides the module,
  the path in the migration stops resolving, and no migration in the app runs.
- **Moving one of those modules needs a migration** for every project that already ran the
  old one, because the path is stored in it.

## Decisions that look like mistakes

- **There are two retries, and they multiply.** `django-domain-events` retries a *delivery*,
  on a schedule kept in the database. This package retries an *HTTP request*, in memory,
  inside one delivery's lease. Say which one wherever a number appears, in a setting, a log
  line or a test. `AUTO_DISABLE_AFTER_DEAD_DELIVERIES` counts deliveries.
- **The inner retry stops at a deadline, not after a number of attempts.** A receiver cannot
  extend its lease. If a request is still running when the lease ends, another worker
  takes the row and this worker's log is rolled back, although the customer may have the
  delivery. `lease_deadline`
  subtracts a whole request timeout, because `stop_before_delay` bounds the next sleep and
  not the request after it.
- **`tenacity` is for the inner retry only.** Its state is in memory, so a deploy in the
  middle of a long backoff would lose the schedule.
- **A published format version is frozen.** An endpoint pins the version it was built
  against, so a change to what one renders is a new version. The fixtures in
  `tests/fixtures/formats/` hold the bytes: never edit one, and never type one by hand.
- **An operator registers formats and a customer only picks one.** A template written by a
  customer would be an injection surface.
- **Matching an endpoint to an event is a data boundary.** `endpoints_for` decides whose
  payload reaches whose URL. With `TENANT_SCOPE_KEY` set, an event without a tenant goes to no
  endpoint, never to all of them.
- **A new event of this package's own joins `INTERNAL_EVENTS`** in
  `delivery/delivery_targets.py`, or every customer subscribed to it hears about another
  customer's endpoint.
- **Read `endpoint.name`, not `endpoint_id`, on a model with that foreign key.** ty cannot see
  the attribute Django adds (astral-sh/ty#1018), and django-stubs does not help. A list that
  shows it needs `select_related`. If only the id will do, declare a bare annotation beside
  the field, not an ignore.

## Tests

- Stub `httpx2.MockTransport`, the transport the code calls. `respx` would install `httpx`, a
  second client that this package does not use.
- A retry test says which of the two retries it counts.
- Test the lease by running past it, not by reading the policy object.
- A signature test verifies the bytes that were sent, not the signer's own output.
- `tests/conftest_settings.py` lists this app before `django_domain_events` on purpose: in that
  order the receiver is declared before any project's events are.
- The suite runs on SQLite. What needs a real server is tested in `django-domain-events`.

## Types

- `Any` only for what has no type to name: Django's own `Any`, a setting, an event's payload.
  Otherwise a dataclass rather than a `dict[str, Any]`.

## Releasing

- A merge to `main` publishes only when the version in `version.py` has no tag yet. A release
  is a PR from `release/X.Y.Z` that includes `make release-bump VERSION=X.Y.Z`.
- If any step of a release fails, re-run the job. Once the tag exists, a re-run on the tagged
  commit skips the upload and does the rest. Never push the tag by hand: it stands for a
  finished upload, so the re-run would never make one.
- PyPI trusts the workflow file `release.yml` and the environment `pypi` by name. Renaming
  either breaks the next release, and no check here fails first.
