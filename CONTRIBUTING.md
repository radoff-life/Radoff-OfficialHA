# Contributing to the Radoff Home Assistant integration

Thanks for taking the time to contribute. This document covers the basics:
how to run the development harness, how to lint your changes, and the
branching/versioning conventions this repository follows.

## Setting up the development harness

This repository ships a dev container (`.devcontainer.json`) and a set of
helper scripts (`scripts/setup`, `scripts/develop`, `scripts/lint`) to run a
local Home Assistant instance against your working copy of the integration.

To set it up:

1. Open the repository in the dev container (VS Code: **Dev Containers:
   Reopen in Container**), or set up a local Python 3.14 (3.14.2 or later)
   virtual environment and run `scripts/setup`. Outside the dev container a
   C++ compiler is also needed (on Debian/Ubuntu: `build-essential`): some
   packages Home Assistant installs at startup ship no prebuilt wheels for
   Python 3.14, and without a compiler the voice assistant integrations fail
   to set up.
2. Run `./scripts/develop` to start Home Assistant against the local dev
   harness (`.devcontainer/config/`).
3. Configure your Radoff account against your local instance to exercise
   the integration end to end.

**Do not commit anything under `.devcontainer/config/` other than
`configuration.yaml`.** Home Assistant writes your Radoff account credentials
and Cognito tokens to `.devcontainer/config/.storage/` on first run; this
path is excluded via `.gitignore` and must stay that way.

## Linting

```bash
./scripts/lint
```

This runs `ruff format .` followed by `ruff check . --fix`, using the rules
in `.ruff.toml`. CI runs `./scripts/lint --check`, which reports the same
findings without changing any file and fails on them; please run the script
locally before opening a pull request.

## Comments

This repository is public, and none of it is read only by us. Comment every
part of it for someone who has no access to our issue tracker.

Keep what answers **what this does**, and **which external constraint that
isn't visible in the code forces it to do it that way** - the API's shared
request quota, a device's reporting cadence, a field the backend sends
without a unit. Drop what answers **how we got here**.

Two rules hold everywhere:

- **Never write an internal identifier** - a ticket key, a commit hash, a
  path to a file we don't distribute - or a narrative turn: "previously",
  "used to", "unlike", "this card", "introduced by", "now that", "we
  decided".
- **Never write a value that belongs to our infrastructure** and not to the
  code: a Cognito pool or app client other than the one the integration
  ships, an account, a tenant. Those are never committed.

What the rest looks like depends on who reads it.

**`custom_components/`** ships to users through HACS. Comment it as a
library, not as a work log.

- Module docstring: one line; up to three only for a contract the signatures
  don't show. Class, function and method docstrings: one imperative line,
  with `Args`/`Returns`/`Raises` only where the signature isn't enough.
- Inline comments: only where the code looks wrong and isn't. Two lines at
  most, present tense, about behaviour rather than about the choice.

**`tests/`** is read by whoever has just turned one red. The docstring has to
say what breaks, which is exactly what makes a ticket reference useless.

- Test docstring: **one line, present tense, stating the invariant the test
  guarantees** - and it must not promise more than the assertions check. If
  the test gives less than you want to write, the docstring comes down; the
  assertions are a separate change.
- Module docstring: two lines of summary plus one line listing the areas the
  file covers.
- No comparison with how the code used to behave, and no note addressed to
  whoever reviews the change.

**`scripts/`** holds one-shot tools run by hand. Their opening docstring is
the only documentation they have: keep the usage - the command, the
environment variables, what the script does *not* verify and why - and drop
the account of which change produced it.

**`.ruff.toml`**: one or two lines per `per-file-ignores` entry, saying why
that file is exempt. An entry whose file no longer exists goes with it.

The rationale belongs in the ticket, which has a date and an author. A
comment that outlives the behaviour it describes costs more than no comment
at all.

## Logging

A default Home Assistant installation writes `WARNING` and above to
`home-assistant.log`, and users paste that file into public issues without
rereading it. `DEBUG` is off until someone turns it on for this integration,
on purpose, and turns it off again afterwards. Every rule below follows from
that one difference.

- **`DEBUG`** - what a maintainer needs to follow one poll, one migration,
  one request. Verbose is fine: nobody reads it who did not ask for it.
- **`INFO`** - something a user may want to find again later, such as what a
  migration did to their entities.
- **`WARNING`** - the integration is degraded, or made a choice the user may
  want to revisit, and the line says what to do about it.
- **`ERROR`** - the integration cannot do its job until someone acts.
  `_LOGGER.exception` adds a traceback and belongs to a failure that is a
  bug, not to one the user is expected to hit.

`const.py` declares which fields are held back, in three sets, and the level
a field may be written at follows from the set it is in:

| Set | Diagnostics dump | Log |
| --- | --- | --- |
| `SECRETS` | Redacted | Nowhere, `DEBUG` included |
| `PERSONAL` | Redacted | Nowhere: `entry_id` tells two entries apart without naming whoever owns them |
| `TENANT` | Redacted | `DEBUG` only |

Two things that rule does not say:

- It bans the **value**, not the information. A serial cut to its last four
  characters (`redact.short_serial`) identifies no device, and is allowed
  above `DEBUG`; so is an `entity_id`, which the interface shows anyway.
- It cannot reach inside a string. Text this integration did not write - a
  backend error body, a third-party exception message - goes through
  `redact.scrub` before it is logged or carried into an exception message,
  since redaction by key name never sees a value that arrived as part of a
  sentence.

**When a field joins one of the three sets, the log points are reviewed in
the same change.** The three readers of the declaration - the dump, the
levels, the scrubber - are what makes that a mechanical review rather than a
judgement call, and `tests/test_log_privacy.py` is what makes it fail out
loud when it is skipped.

## Tests

This repository has an automated `pytest` suite under `tests/`, built on
`pytest-homeassistant`. It mocks the Radoff API at the
transport level (`requests_mock` for HTTP, `AWSSRP.authenticate_user` for
the Cognito SRP handshake) and exercises auth, domain discovery, entity
construction and config entry migration the same way Home Assistant itself
does - no real network access or Radoff account is needed or used.

Install the test dependencies (in addition to `requirements.txt`) and run
the suite from the repository root:

```bash
pip install -r requirements-test.txt
pytest
```

`pytest.ini` enables coverage reporting with a non-regressive floor (60%,
`--cov-fail-under`) - this is a safety net, not a target: it should only
ever go up as more of the integration gets covered. Fixture payloads live
under `tests/fixtures/` as JSON. They are synthetic but keep the real shape
of the API's responses - same keys, value types, nesting, pagination and
error bodies - while every identifier, name, timestamp and reading in them
is invented. `measures_ranges/` and `public/measures_ranges/` are the
exception: each is the measurement catalogue exactly as the Radoff API and
its public layer serve it, the same for every account. `public/` holds what only
the public layer answers; the device and domain lists have the same shape on
both.
`tests/conftest.py` documents the mocking helpers built on top of them.

Please still describe any manual verification against the dev harness in
your pull request when a change is not fully exercised by the automated
suite (e.g. a real-account-only behaviour).

## Branching and versioning

- Branch off `main` for your change; open a pull request against `main`.
  An accepted change is not merged here: it reaches `main` with the next
  release, together with the rest of that release.
- Keep pull requests scoped to one change where practical - it makes review
  and, if needed, revert much easier.
- The integration follows the version declared in
  `custom_components/radoff/manifest.json`. Contributors should not bump this
  version themselves; it is updated as part of the release process.
- All CI checks must pass before a pull request is accepted (see below).

## Continuous integration

GitHub Actions run five checks on every push to `main` and every pull
request. The first four are commands you can run locally:

- **Lint**: `./scripts/lint --check`.
- **Mypy**: `./scripts/typecheck`, mypy in strict mode with the options in
  `mypy.ini`. It needs `uv`, and network access the first time.
- **Test**: `pytest`, with the coverage floor described above.
- **Hassfest**: the official hassfest action, on the latest Home Assistant.
  `./scripts/hassfest` runs the same validator at the Home Assistant version
  pinned in `requirements.txt`, so its result can differ. It needs `uv` and
  network access.
- **HACS**: the HACS action, which validates the repository as HACS sees it.

A pull request is accepted only once all five are green.