# Changelog


## %%version%% (unreleased)

### Changes

* Document the single Python environment in the deploy README. [Christian Studer]

* One Python environment for the server and the deploy scripts. [Christian Studer]

  setup-env.sh builds it with uv in INSTALL_DIR/venv: OpenTAXII from the
  checkout with the versions of uv.lock, gunicorn, misp-cabby and the database
  driver, with venv/ linking to it. install runs setup-env.sh, so a git pull
  then install updates the server; the release-wheel settings are ignored.

* Document uv sync as the way to install and develop OpenTAXII. [Christian Studer]

* Move OpenTAXII's dependencies into pyproject.toml, locked by uv. [Christian Studer]

  pyproject.toml now holds the package metadata, the dependencies, the
  database drivers as extras and the dependency groups of the tests, linters,
  docs and deploy scripts; uv.lock pins every version. tox, CI and Docker read
  it instead of the requirements files. The pinned tools are updated (mypy 2,
  black 26, isort 9) and the unused pytest-pythonpath is dropped.

* Document `setup-env.sh` in the deploy README. [Christian Studer]

* Document the restructured `opentaxii-ctl.py` in the deploy README. [Christian Studer]

* Restructure `opentaxii-ctl.py` around one transfer engine. [Christian Studer]

  misp-cabby and curl transfers now share the same paging, push and retry
  code, and Ctl is split into one class per area. Traces redact secrets before
  shortening them, reports redact the token signing secret, `~` in the config
  expands as in bash, and help is generated from the command parsers.

* Create a "Feed" collection by default. [Christian Studer]

  Both scripts defaulted LOCAL_COLLECTION_TITLE to empty, so leaving it out of
  the config created no collection, unlike what the example config showed.
  The example now also names its four placeholders.

* Document `opentaxii.py` in the deploy README. [Christian Studer]

  Covers the Python requirement, the configuration syntax the script
  accepts, per-command help, and the two helper modes it runs itself in.

* Suggest smaller pages on gateway errors and read timeouts. [Christian Studer]

  A 502/503/504 from a proxy in front of a slow TAXII server, or a page that
  takes longer than HTTP_TIMEOUT, now points at --limit, not only at the network.

### Fix

* Format type ignore comments with Black 26.12. [Alexandre Dulaunoy]

* Silence a mypy error in the length check of STIX objects. [Christian Studer]

* Keep the run going when a refused object's id is not valid UTF-8. [Christian Studer]

  Writing such an id to the list of refused objects or to the run log raised
  UnicodeEncodeError and stopped `sync`.

* Refuse invalid STIX objects with HTTP 400 instead of a server error. [Christian Studer]

  Any exception while checking an object, and objects stix2 accepts but the
  database cannot store (no `id`, timestamps without milliseconds, custom
  objects with an `id` too long or not ASCII), made the server answer 500:
  `opentaxii-ctl.py sync` stopped instead of setting the object aside.

* Retry slow pages sooner and with fewer objects. [Christian Studer]

  Some pages still fail all 5 retries: even 50 objects can take longer
  than the remote proxy's 300 seconds. Each retry now asks for 20% of the
  page limit fewer objects instead of 10%, never under 10% of it
  (--limit 100: 80, 60, 40, 20, 10). After HTTP 504 or no answer in time,
  the failed request already waited minutes, so the retry follows at
  once, then after 2, 4, 8 and 16 seconds. HTTP 502 and 503 keep the long
  pauses, time for a server restart.

* Ask for fewer objects each time a failed page is retried. [Christian Studer]

  Some pages fail all 5 retries because they take longer than the remote
  proxy's 300 seconds to load. Each retry now asks for 10% of the page limit
  fewer objects, rounded up and never under 1 (--limit 100: 90, 80 ... 50),
  with the same `next` token. The next page goes back to the full limit.

* Retry pages on HTTP 502 and 503 too, for up to 15 minutes. [Christian Studer]

  The remote proxy answers 502 when OpenCTI fails for a moment, and one such
  answer stopped a long sync. A page that times out or gets HTTP 502, 503 or
  504 is now asked for again after 30 seconds, then 1, 2, 4 and 8 minutes.
  A `--next` token encoded twice (%253D, copied from an older run's log) is
  now decoded fully.

* Retry a page that times out in `sync`, `copy` and `pull` [Christian Studer]

  On a remote server, timeouts hit random pages, whatever the page size. A page
  with no answer within HTTP_TIMEOUT, or with HTTP 504 from a proxy, is now asked
  for again after 30 seconds, up to 3 times, with the same `next` token and
  limit. With misp-cabby, the retry uses new connections, in case a firewall
  dropped the kept-alive one.

* Accept a URL-encoded `--next` token in both scripts. [Christian Studer]

  A token copied from a request URL in the run log ends in %3D instead of =.
  The scripts encoded it a second time, so the server couldn't decode it and
  answered HTTP 500.

* Sort `--match` filters the same way in both scripts. [Christian Studer]

  The shell script sorted them by locale, the Python one by code point: with
  several filters, switching scripts lost the watermark.

* Redact the token signing secret in `opentaxii-ctl.sh` reports. [Christian Studer]

  The report printed opentaxii.yml with the generated secret in clear: only
  secrets from the config were redacted.

* Don't repeat answered or timed-out TAXII requests with curl. [Christian Studer]

  The curl replay only helps when the server never answered. After a 504 or a
  read timeout it sent the slow page request again and added up to
  HTTP_TIMEOUT to every failure, then based the hint on its own timeout.

### Other

* Merge pull request #17 from chrisr3d/opentaxii-deploy. [Alexandre Dulaunoy]

  Added `opentaxii-ctl` script to install and run OpenTAXII on a Debian/Ubuntu host

* Merge branch 'opentaxii-deploy' of github.com:chrisr3d/opentaxii. [Christian Studer]

* Add: `setup-env.sh` to set up the Python environment of both scripts. [Christian Studer]

  `install` created the misp-cabby virtualenv under INSTALL_DIR, so `uninstall`
  and `purge` deleted it, and `opentaxii-ctl.py` ran with whatever `python3`
  the system had. `setup-env.sh` now installs `python3` when it's missing and
  creates `venv/` next to the scripts, with misp-cabby. `opentaxii-ctl.py`
  restarts itself with that Python, and `opentaxii-ctl.sh` runs its helpers
  with it. `install-client`, `CLIENT_VENV` and `CABBY_PACKAGE` are removed.

* Add: `opentaxii-ctl.py`, a Python version of the install and sync script. [Christian Studer]

  Same commands, options, configuration file, logs and state files as
  opentaxii-ctl.sh, with only the Python 3.10+ standard library. The
  misp-cabby and OpenTAXII helpers are no longer embedded heredocs: the
  script runs itself in the client and server virtualenvs.

* Add: `opentaxii-ctl` script to install and run OpenTAXII on a Debian/Ubuntu host. [Christian Studer]

  The script also copies objects to and from a remote TAXII 2.1 server,
  incrementally, and bundles redacted diagnostics when a run fails.

* Merge branch 'master' of github.com:misp/opentaxii. [Christian Studer]

* Merge pull request #18 from MISP/codex/taxii-21-docs. [Alexandre Dulaunoy]

  Document TAXII 2.1 setup, permissions and STIX exchange

* Document TAXII 2.1 setup, permissions and STIX exchange. [Alexandre Dulaunoy]

* Merge pull request #15 from MISP/codex/lax-stix-reference-validation. [Alexandre Dulaunoy]

  Allow missing STIX references with an optional strict mode

* Allow missing STIX references with an optional strict mode. [Alexandre Dulaunoy]

* Merge pull request #16 from MISP/codex/pypy-xml-ci. [Alexandre Dulaunoy]

  Work around the PyPy XML abort in tox

* Constrain lxml in PyPy tox environments. [Alexandre Dulaunoy]

* Merge pull request #14 from MISP/codex/pypi-only-publishing. [Alexandre Dulaunoy]

  Limit the publish workflow to PyPI

* Limit the publish workflow to PyPI. [Alexandre Dulaunoy]


## 1.0.0 (2026-11-23)

### Changes

* [version] 1.0.0 release. [Alexandre Dulaunoy]

### Fix

* Spec_version & version from modified/created. [Magsen ABBE]

* Broken readthedocs build by updating readthedocs.yaml. [zed tan]

  - Updated ubuntu version pin
  - Updated required python version

* Broken sphinx build. [zed tan]

  - Upgraded sphinx and sphinx-rtd-theme to latest versions
  - Removed pin on sphinxcontrib-applehelp==1.0.7, as earlier dep
    conflicts with older versions of sphinx is resolved by upgrading
    sphinx
  - removed readthedocs-sphinx-search==0.1.1; see
    https://github\[.\]com/readthedocs/readthedocs-sphinx-search/issues/144
    - removed corresponding sphinx_search.extension from conf.py

### Other

* Merge pull request #13 from MISP/codex/misp-opentaxii-pypi. [Alexandre Dulaunoy]

  Publish the MISP fork as misp-opentaxii

* Repair GitHub release assets on workflow reruns. [Alexandre Dulaunoy]

* Publish the MISP fork as misp-opentaxii. [Alexandre Dulaunoy]

* Merge pull request #12 from MISP/codex/use-misp-taxii-packages. [Alexandre Dulaunoy]

  Use MISP TAXII packages from PyPI

* Use MISP TAXII packages from PyPI. [Alexandre Dulaunoy]

* Merge pull request #10 from MISP/codex/taxii-2.1-authentication-challenge. [Alexandre Dulaunoy]

  Add authentication challenges to TAXII 2.1 HTTP 401 responses

* Advertise authentication schemes on TAXII 2.1 unauthorized responses. [Alexandre Dulaunoy]

* Merge pull request #11 from MISP/codex/isolate-test-sqlite-databases. [Alexandre Dulaunoy]

  Prevent SQLite test fixture I/O errors on PyPy

* Isolate SQLite files between tests. [Alexandre Dulaunoy]

* Merge pull request #9 from MISP/codex/mermaid-database-schema. [Alexandre Dulaunoy]

  Document the database schema with MISP-style Mermaid diagrams

* Document the database schema with MISP-style Mermaid diagrams. [Alexandre Dulaunoy]

* Merge pull request #8 from MISP/codex/misp-2026-copyright. [Alexandre Dulaunoy]

  Credit the MISP Project in the 2026 copyright

* Credit the MISP Project in the 2026 copyright. [Alexandre Dulaunoy]

* Merge pull request #7 from MISP/codex/misp-feed-round-trip. [Alexandre Dulaunoy]

  Test the MISP OSINT feed round trip through OpenTAXII

* Test the MISP OSINT feed round trip with Cabby. [Alexandre Dulaunoy]

* Merge pull request #6 from MISP/codex/taxii-2.1-media-negotiation. [Alexandre Dulaunoy]

  Fix TAXII 2.1 media type negotiation

* Accept equivalent TAXII 2.1 media headers. [Alexandre Dulaunoy]

* Merge pull request #5 from MISP/codex/credit-misp-maintenance. [Alexandre Dulaunoy]

  Credit the MISP Project as maintainer of OpenTAXII

* Credit the MISP Project as maintainer of this fork. [Alexandre Dulaunoy]

* Merge pull request #4 from MISP/codex/quarto-github-pages. [Alexandre Dulaunoy]

  Publish OpenTAXII documentation on GitHub Pages with Quarto

* Publish the OpenTAXII documentation as a Quarto book. [Alexandre Dulaunoy]

* Merge pull request #3 from MISP/codex/taxii-2.1-pagination. [Alexandre Dulaunoy]

  Fix TAXII 2.1 pagination for tied timestamps

* Match TAXII pagination cursors in endpoint test mocks. [Alexandre Dulaunoy]

* Preserve tied records in TAXII 2.1 pagination. [Alexandre Dulaunoy]

* Merge pull request #2 from MISP/codex/remove-docker-hub-publishing. [Alexandre Dulaunoy]

  Remove Docker Hub publishing

* Use the checked-out Compose examples in the Docker guide. [Alexandre Dulaunoy]

* Build OpenTAXII locally in Docker examples. [Alexandre Dulaunoy]

* Remove Docker Hub publishing. [Alexandre Dulaunoy]

* Merge pull request #1 from MISP/codex/python-3.12-ci. [Alexandre Dulaunoy]

  Test OpenTAXII on Python 3.12

* Use the minimal PyMySQL dependency for CI. [Alexandre Dulaunoy]

* Use PyMySQL for PyPy database tests. [Alexandre Dulaunoy]

* Test OpenTAXII on Python 3.12. [Alexandre Dulaunoy]

* Merge pull request #300 from eclecticiq/docker-push-use-pep440. [eric-eclecticiq]

* Docker: Replace semver with pep440 to make tag. [Eric Masseran]

* Merge pull request #298 from eclecticiq/update-release-notes. [eric-eclecticiq]

  Update release notes

* Update version to beta. [Eric Masseran]

* Update release notes. [Eric Masseran]

* Merge pull request #297 from eclecticiq/get-objects-performance-optimization. [eric-eclecticiq]

  Get objects performance optimization

* Remove leftover. [Eric Masseran]

* Use scalar subquery instead. [Eric Masseran]

* Fix query and even simplified. [Eric Masseran]

* Fix group by. [Eric Masseran]

* Add collection to index. [Eric Masseran]

* Do not count more than necessary. [Eric Masseran]

* Optimize first and last. [Eric Masseran]

* Merge pull request #240 from MagsenAbbeThales/master. [eric-eclecticiq]

  fix: spec_version & version from modified/created

* Fix format. [Eric Masseran]

* Update opentaxii/taxii2/utils.py. [eric-eclecticiq]

* Add test get_object_version. [Eric Masseran]

* Better doc and move as docstring. [Eric Masseran]

* Use 0 zero date for no version object. [Eric Masseran]

* Fix test. [Eric Masseran]

* Add tests. [Eric Masseran]

* Revert .gitignore. [eric-eclecticiq]

* Revert stringify id 2. [eric-eclecticiq]

* Revert stringify id. [eric-eclecticiq]

* Merge branch 'master' into master. [eric-eclecticiq]

* Merge pull request #275 from meetghodasara-crest/bugfix/delete-objects-from-collection. [eric-eclecticiq]

  Fix issue with object deletion from collections

* Update test in test_taxii2_sqldb.py. [eric-eclecticiq]

* Fix issue with object deletion from collections. [“meet.ghodasara”]

* Merge pull request #296 from eclecticiq/add-docker-push. [eric-eclecticiq]

  Add docker build and push github action

* Shorten name. [Eric Masseran]

* Remove sha meta. [Eric Masseran]

* Enable customize image tag. [Eric Masseran]

* Revert "Keep default meta for image" [Eric Masseran]

  This reverts commit 7d550d2e01ce125219232de8b1e53376b23f840f.

* Keep default meta for image. [Eric Masseran]

* Update job name. [Eric Masseran]

* Only login and push for non MR run. [Eric Masseran]

* Fix variable ref. [Eric Masseran]

* Move condition only for Pypi job. [Eric Masseran]

* Fix syntax. [Eric Masseran]

* Add docker build and push github action. [Eric Masseran]

* Merge pull request #269 from eclecticiq/dependabot/pip/gunicorn-22.0.0. [eric-eclecticiq]

  Bump gunicorn from 20.0.4 to 22.0.0

* Fix type. [Eric Masseran]

* Merge remote-tracking branch 'origin' into dependabot/pip/gunicorn-22.0.0. [Eric Masseran]

  * origin:
    Use constant containers
    Fix tests
    Fix test 2
    Fix test
    Add test forgotten
    Test Account model permission setter
    Fix test
    Pin SQLalchemy to less than 2.0
    Type OpenTAXIIAuthAPI and subclass
    Consider --admin flag in CLI
    Add TAXII2 in the default config
    Put back TAXII2 independant read write permission
    Move TAXII1 collection perssion check
    Fix types
    Fix can_read & can_write
    Fix legagy ENV in docker build
    Title case

* Merge pull request #292 from eclecticiq/fix-collection-can-read-write. [eric-eclecticiq]

  Fix TAXII2 collection can_read and can_write

* Use constant containers. [Eric Masseran]

* Fix tests. [Eric Masseran]

* Fix test 2. [Eric Masseran]

* Fix test. [Eric Masseran]

* Add test forgotten. [Eric Masseran]

* Test Account model permission setter. [Eric Masseran]

* Put back TAXII2 independant read write permission. [Eric Masseran]

* Move TAXII1 collection perssion check. [Eric Masseran]

* Fix types. [Eric Masseran]

* Fix can_read & can_write. [Eric Masseran]

* Fix legagy ENV in docker build. [Eric Masseran]

* Title case. [Eric Masseran]

* Merge pull request #294 from eclecticiq/create-account-admin-fix. [eric-eclecticiq]

  Consider --admin flag when creating an account from the CLI

* Type OpenTAXIIAuthAPI and subclass. [Eric Masseran]

* Consider --admin flag in CLI. [Eric Masseran]

* Merge pull request #293 from eclecticiq/add-taxii2-default-config. [eric-eclecticiq]

  Add TAXII2 in the default config

* Fix test. [Eric Masseran]

* Pin SQLalchemy to less than 2.0. [Eric Masseran]

* Add TAXII2 in the default config. [Eric Masseran]

* Merge remote-tracking branch 'origin' into dependabot/pip/gunicorn-22.0.0. [Eric Masseran]

  * origin: (62 commits)
    Fix merging
    Align isort check
    ignore blame to sort import
    Sort import on the codebase
    Add isort
    Ignore blame for black format applied to codebase
    Update python version for publishing
    Drop python 3.8 and 3.9
    Remove sqlalchemy 1.3
    Make it flake8 compatible
    Apply black format to the codebase
    Add black to the project and CI
    Install base dep for pypy
    Clean requirements
    Better tox config to install deps
    Force sqlalchemy 1.4 at least
    Fix pypy installation
    Add some docstrings
    Do not install mypy for Pypy env
    Remove sqlalchemy 1.3
    ...

* Merge pull request #289 from eclecticiq/fix-uuid-json-encoding. [eric-eclecticiq]

  Fix UUID json serialization

* Fix merging. [Eric Masseran]

* Merge remote-tracking branch 'origin' into fix-uuid-json-encoding. [Eric Masseran]

  * origin:
    Align isort check
    ignore blame to sort import
    Sort import on the codebase
    Add isort
    Ignore blame for black format applied to codebase
    Update python version for publishing
    Drop python 3.8 and 3.9
    Remove sqlalchemy 1.3
    Make it flake8 compatible
    Apply black format to the codebase
    Add black to the project and CI

* Merge pull request #290 from eclecticiq/add-black-format. [eric-eclecticiq]

  Add standard format

* Align isort check. [Eric Masseran]

* Merge remote-tracking branch 'origin' into add-black-format. [Eric Masseran]

  * origin:
    Update python version for publishing
    Drop python 3.8 and 3.9
    Remove sqlalchemy 1.3

* Merge pull request #291 from eclecticiq/remove-eol-software-end-2025. [eric-eclecticiq]

  Remove EOL software end 2025

* Update python version for publishing. [Eric Masseran]

* Drop python 3.8 and 3.9. [Eric Masseran]

* Remove sqlalchemy 1.3. [Eric Masseran]

* Ignore blame to sort import. [Eric Masseran]

* Sort import on the codebase. [Eric Masseran]

* Add isort. [Eric Masseran]

* Ignore blame for black format applied to codebase. [Eric Masseran]

* Make it flake8 compatible. [Eric Masseran]

* Apply black format to the codebase. [Eric Masseran]

* Add black to the project and CI. [Eric Masseran]

* Install base dep for pypy. [Eric Masseran]

* Clean requirements. [Eric Masseran]

* Better tox config to install deps. [Eric Masseran]

* Force sqlalchemy 1.4 at least. [Eric Masseran]

* Fix pypy installation. [Eric Masseran]

* Add some docstrings. [Eric Masseran]

* Do not install mypy for Pypy env. [Eric Masseran]

* Remove sqlalchemy 1.3. [Eric Masseran]

* Update python version for publishing. [Eric Masseran]

* Use correct 3.10 version. [Eric Masseran]

* Fix types. [Eric Masseran]

* Drop python 3.8 and 3.9 support. [Eric Masseran]

* Ignore false positive flake8 errors. [Eric Masseran]

* Type opentaxii/persistence/sqldb/api.py. [Eric Masseran]

* Type tests/ [Eric Masseran]

* Add init files in tests/ and update imports. [Eric Masseran]

  Avoid issues to detect correct packages and allow relative imports

* Use UUID for api_root_id. [Eric Masseran]

* Docker compose doc update. [Eric Masseran]

* Fix compatibility with python 3.8. [Eric Masseran]

* Add mypy in env and CI. [Eric Masseran]

* Fix types. [Eric Masseran]

* Fix some typing issues. [Eric Masseran]

* Fix str vs UUID usage. [Eric Masseran]

* Merge pull request #287 from eclecticiq/stix2-doc. [eric-eclecticiq]

  Add TAXII2 doc and docker example

* Apply suggestions from code review. [eric-eclecticiq]

* Merge remote-tracking branch 'origin' into stix2-doc. [Eric Masseran]

  * origin:
    Update changelog
    Add fix spec_version in changes (oversight)
    Fix function call
    Fix: broken readthedocs build by updating readthedocs.yaml
    Fix: broken sphinx build
    Fix tests related to spec_version change
    Enable to provide the ID
    Remove wrongly added docs
    Add --public and --id params to add_api_root_cli

* Added a default of False for the taxii2 “public_discovery” config field. [Andrew Beard]

* Described missing taxii2 config fields that have already been implemented. [Andrew Beard]

* Update the doc. [Eric Masseran]

* Add example TAXII2 compose setup. [Eric Masseran]

* Add accounts doc. [Eric Masseran]

* Add doc how to contact the STIX 2 server. [Eric Masseran]

* Remove outdated file. [Eric Masseran]

* Do not hide errors. [Eric Masseran]

* Merge pull request #288 from eclecticiq/clean-vars. [eric-eclecticiq]

  Clean env vars

* Explicit mount data configuration in compose file. [Eric Masseran]

* Remove unused user and pass variable. [Eric Masseran]

* Add prefix to not be a opentaxii env var config. [Eric Masseran]

* Merge pull request #283 from eclecticiq/add-api-root-cli-params. [eric-eclecticiq]

  Add --public and --id params to the CLI opentaxii-add-api-root

* Update changelog. [Eric Masseran]

* Add fix spec_version in changes (oversight) [Eric Masseran]

* Fix function call. [Eric Masseran]

* Merge remote-tracking branch 'origin' into add-api-root-cli-params. [Eric Masseran]

  * origin:
    Fix tests related to spec_version change

* Enable to provide the ID. [Eric Masseran]

* Remove wrongly added docs. [Eric Masseran]

* Add --public and --id params to add_api_root_cli. [Eric Masseran]

* Merge pull request #286 from eclecticiq/fix-update-readthedocs-yaml-to-comply-with-min-sphinx. [Zed Tan]

* Merge pull request #285 from eclecticiq/fix-sphinx-build. [Zed Tan]

* Merge pull request #284 from eclecticiq/fix-spec-version-tests. [eric-eclecticiq]

  Fix tests related to spec_version change

* Fix tests related to spec_version change. [Eric Masseran]

* Merge pull request #265 from eclecticiq/restructure-documentation. [eric-eclecticiq]

  Restructured documentation for better readability

* Make some changes and fix some doc links. [Eric Masseran]

* Pin applehelp to be compatible with sphinx 4.x. [Eric Masseran]

* Restructured documentation for better readability. [Nathan van Schoote]

* Merge pull request #276 from meetghodasara-crest/bugfix/spec-version-value-correction. [eric-eclecticiq]

  Return the correct value of spec_version in response data

* Bug fix to return correct spec_version value in response instead of object type. [“meet.ghodasara”]

* Merge pull request #263 from eclecticiq/update-entrypoint. [eric-eclecticiq]

  Updated entrypoint.sh with new config conventions

* Fixed taxii1 tag. [Nathan van Schoote]

* Updated entrypoint.sh with new config conventions. [Nathan van Schoote]

* Bump gunicorn from 20.0.4 to 22.0.0. [dependabot[bot]]

  Bumps [gunicorn](https://github.com/benoitc/gunicorn) from 20.0.4 to 22.0.0.
  - [Release notes](https://github.com/benoitc/gunicorn/releases)
  - [Commits](https://github.com/benoitc/gunicorn/compare/20.0.4...22.0.0)

  ---
  updated-dependencies:
  - dependency-name: gunicorn
    dependency-type: direct:production
  ...

* Merge pull request #266 from eclecticiq/update-gh-actions. [eric-eclecticiq]

  Fix broken 3.8 SQLite test pipeline

* Dispose DB connections as a teardown fixture. [Eric Masseran]

* Recreate tox. [Eric Masseran]

* Update GH action versions. [Eric Masseran]

* Merge pull request #259 from eclecticiq/remove-mypy-extension. [eric-eclecticiq]

  Remove unused mypy_extensions dependency

* Update CHANGES.rst. [eric-eclecticiq]

* Remove unused mypy_extensions dependency. [eric-eclecticiq]

* Merge pull request #256 from eclecticiq/dependency_cleanup. [saaj]

  Update Python versions, pin Ubuntu and service database images

* Target v0.10.0. [saaj]

* Update Pythons, pin Ubuntu and service database images. [saaj]


## 0.9.3 (2022-10-11)

### Other

* Merge pull request #246 from eclecticiq/public-write. [erwin-eiq]

  Public write support

* Codestyle. [Erwin Junge]

* Changelog and version bump. [Erwin Junge]

* Add public write support. [Erwin Junge]


## 0.9.2 (2022-08-26)

### Other

* Merge pull request #238 from eclecticiq/improve-doc-navigation. [erwin-eiq]

  Update build params for better navigation and to use sphinx_rtd_theme

* Version bump. [Erwin Junge]

* Show page subheaders in left nav. [zed tan]

* Fix bad extension reference; fix theme name typo; fixed bad theme nav header background. [zed tan]

* Bump readthedocs python version to 3.9 to match version repo is tested with. [zed tan]

* Update build params for better navigation and to use sphinx_rtd_theme. [zed tan]

  Updated .readthedocs.yaml to:

  - Use more explicit build parameters
  - explicitly use 'dirhtml' as output for pretty urls

  Updated conf.py to:

  - include 'sphinx_rtd_theme' and 'readthedocs-sphinx-search' extensions,
    which were already included in docs/requirements.txt
  - set theme to 'sphinx_rtd_theme'
  - replace html config with sphinx_rtd_theme config

  What this means:

  - automatically populate sidebar instead of explicitly populating it
  - sidebar should now contain all docs. now, you can navigate the docs
    through that instead of having to navigate almost exclusively through
    the 'next' and 'previous' buttons

* Merge pull request #239 from eclecticiq/interrogate-114-workaround. [erwin-eiq]

  Drop interrogate target by 0.1

* Drop interrogate target by 0.1. [Erwin Junge]

  This is temporary workaround for https://github.com/econchick/interrogate/issues/114


## 0.9.1 (2022-07-11)

### Other

* Merge pull request #235 from eclecticiq/taxii2-raise-unauth. [erwin-eiq]

  Taxii2 raise unauth

* Version bump. [Erwin Junge]

* Implement `raise_unauthorized` for taxii2. [Erwin Junge]


## 0.9.0 (2022-06-13)

### Other

* Update changelog. [Erwin Junge]

* Merge pull request #233 from eclecticiq/allow-custom-stix-content-by-default. [erwin-eiq]

  By default the envelope should allow custom properties in STIX object

* Version bump. [Erwin Junge]

* Add config option for allow_custom_properties. [Erwin Junge]

* Simplify test setup. [Erwin Junge]

* Add test for custom property. [Erwin Junge]

* By default the envelope should allow custom properties in STIX object. [Aukjan van Belkum]


## 0.8.0 (2022-06-05)

### Other

* Merge pull request #231 from eclecticiq/nested-job-and-details. [erwin-eiq]

  Nest details inside job and allow counts without details

* Nest details inside job and allow counts without details. [Erwin Junge]


## 0.7.0 (2022-05-27)

### Other

* Merge pull request #230 from eclecticiq/nest-taxii2-urls. [erwin-eiq]

  Nest taxii2 endpoints under `/taxii2/`

* Nest taxii2 endpoints under `/taxii2/` [Erwin Junge]


## 0.6.0 (2022-05-25)

### Other

* Merge pull request #229 from eclecticiq/public-discovery. [erwin-eiq]

  Public discovery

* Bump version. [Erwin Junge]

* Add support for publicly readable taxii 2 api roots. [Erwin Junge]

* Add `public_discovery` option to taxii2 config. [Erwin Junge]

  This enables unauthenticated access to `/taxii2/`


## 0.5.0 (2022-05-24)

### Other

* Merge pull request #228 from eclecticiq/public-collection-access. [erwin-eiq]

  Public collection access

* Update changelog and bump version. [Erwin Junge]

* Add docstring. [Erwin Junge]

* Codestyle. [Erwin Junge]

* Add public access to collections. [Erwin Junge]


## 0.4.0 (2022-05-20)

### Other

* Merge pull request #227 from eclecticiq/overridable-next-param. [erwin-eiq]

  Move next_param handling into `OpenTAXII2PersistenceAPI`

* Changelog and version bump. [Erwin Junge]

* Account for possibility of `account` being `None` (unauthorized access) [Erwin Junge]

* Docs improvement. [Erwin Junge]

* Codestyle. [Erwin Junge]

* Move next_param handling into `OpenTAXII2PersistenceAPI` [Erwin Junge]


## 0.3.0 (2022-04-13)

### Other

* Merge pull request #222 from eclecticiq/taxii2-implementation. [erwin-eiq]

  Add taxii2 reference implementation

* Version bump. [Erwin Junge]

* Only pass parameters to api classes when they accept them. [Erwin Junge]

* Silence warning emitted on config envvar. [Erwin Junge]

* Add database indices. [Erwin Junge]

* Add taxii2 reference implementation. [Erwin Junge]

* Fix broken function calls. [Erwin Junge]

* Use explicit db session everywhere. [Erwin Junge]

* Improve test performance. [Erwin Junge]

* Codestyle. [Erwin Junge]

* Merge pull request #225 from eclecticiq/werkzeug21-master. [erwin-eiq]

  Werkzeug21 master

* Bump version. [Erwin Junge]

* Merge branch '0.2.x' into werkzeug21-master. [Erwin Junge]

* Merge pull request #218 from eclecticiq/2022-01-21-bugfixes. [erwin-eiq]

  2022 01 21 bugfixes

* Bump version. [Erwin Junge]

* Update docs. [Erwin Junge]

* Fix docs. [Erwin Junge]

* Fix bug that prevented booting with only taxii1 config. [Erwin Junge]

* Update `create_engine` call to get rid of warning. [Erwin Junge]

* Fix publish tag glob. [Erwin Junge]

  I thought this was a regex :)

* Merge pull request #216 from eclecticiq/sqlite-multithreading-master. [erwin-eiq]

  Sqlite multithreading master

* Move sqla-graphs dep to docs. [Erwin Junge]

* Version bump. [Erwin Junge]

* Merge branch 'sqlite-multithreading' into sqlite-multithreading-master. [Erwin Junge]

* Merge pull request #214 from eclecticiq/publish-prereleases. [erwin-eiq]

  Publish prereleases

* Publish prereleases. [Erwin Junge]

* Merge pull request #213 from eclecticiq/py310. [erwin-eiq]

  Add python 3.10 support

* Version bump. [Erwin Junge]

* Fix python versions referenced in docs. [Erwin Junge]

* Add python 3.10 support. [Erwin Junge]

* Rename tox github jobs to "test" [Erwin Junge]

* Unbreak interrogate. [Erwin Junge]

* Pull flake8 out of tox. [Erwin Junge]

* Merge pull request #212 from eclecticiq/improve-docs-2021-12-09. [erwin-eiq]

  Make doc coverage check automatically non-decreasing and improve docs

* Dynamically ensure docstring coverage doesn't drop. [Erwin Junge]

* Improve docs. [Erwin Junge]

* Merge pull request #211 from eclecticiq/docs-coverage. [erwin-eiq]

  Get visibility into docstring coverage

* Get visibility into docstring coverage. [Erwin Junge]

* Merge pull request #209 from eclecticiq/fix-docs. [erwin-eiq]

  Fix documentation build issues

* Update changelog. [Erwin Junge]

* Fix api docs not appearing in built docs. [Erwin Junge]

* Fix license link not appearing in built docs. [Erwin Junge]

* Merge pull request #207 from eclecticiq/taxii2enablement. [erwin-eiq]

  Taxii2 enablement

* Update changelog. [Erwin Junge]

* Version bump. [Erwin Junge]

* Switch python2-style classes to python3-style. [Erwin Junge]

* Add taxii2 validation. [Erwin Junge]

* Silence warnings. [Erwin Junge]

* Add taxii2 entities. [Erwin Junge]

* Add taxii2 support to `TAXIIServer` [Erwin Junge]

* Add taxii2 support to ServerConfig. [Erwin Junge]

* Codestyle. [Erwin Junge]

* Merge pull request #206 from eclecticiq/version-bump-0.2.3alpha. [erwin-eiq]

  Version bump 0.2.3alpha

* Version bump 0.2.3alpha. [Erwin Junge]


## 0.2.4 (2022-04-13)

### Other

* Bump version. [Erwin Junge]

* Merge pull request #224 from eclecticiq/werkzeug21. [erwin-eiq]

  Make sure werkzeug <2.1 and >=2.1 work correctly with auth

* Update changelog. [Erwin Junge]

* Update scopefunc for werkzeug upgrade. [Erwin Junge]

* Only run py36 tests against werkzeug<2.1. [Erwin Junge]

* Make sure werkzeug <2.1 and >=2.1 work correctly with auth. [Erwin Junge]


## 0.2.3 (2021-12-27)

### Other

* Merge pull request #215 from eclecticiq/sqlite-multithreading. [erwin-eiq]

  Fix bug in multithreaded use of sqlite

* Version bump. [Erwin Junge]

* Fix bug in multithreaded use of database connections. [Erwin Junge]


## 0.2.2 (2021-11-05)

### Other

* Merge pull request #204 from eclecticiq/prepare-0.2.2. [erwin-eiq]

  0.2.2 to fix docs

* 0.2.2 to fix docs. [Erwin Junge]

* Merge pull request #203 from eclecticiq/fix-badges. [erwin-eiq]

  Fix badges

* Fix readthedocs build. [Erwin Junge]

* Run tox on master and publish results via badge in readme. [Erwin Junge]

* Merge pull request #202 from eclecticiq/version-bump-0.2.2alpha. [erwin-eiq]

  Version bump 0.2.2alpha

* Version bump 0.2.2alpha. [Erwin Junge]


## 0.2.1 (2021-11-04)

### Other

* Merge pull request #201 from eclecticiq/prepare-0.2.1. [erwin-eiq]

  Prepare 0.2.1

* Add github action to publish tagged releases. [Erwin Junge]

* Bump version to 0.2.1. [Erwin Junge]

* Officially add pypy support. [Erwin Junge]

* Update changelog. [Erwin Junge]

* Merge pull request #200 from eclecticiq/updateVersions. [erwin-eiq]

  Ensure latest package updates and using Python 3.9

* Clean Dockerfile. [Gerben Geijteman]

* Improve Docker image and fix docker requirements. [Gerben Geijteman]

* Ensure latest package updates and using Python 3.9. [ggeijteman-eiq]

* Merge pull request #199 from eclecticiq/fix-typos. [erwin-eiq]

  Remove some accidentally committed testing code

* Remove some accidentally committed testing code. [Erwin Junge]

* Merge pull request #198 from eclecticiq/faster-pypy-checks. [erwin-eiq]

  Make pypy checks faster by skipping cov

* Make pypy checks faster by skipping cov. [Erwin Junge]

* Merge pull request #197 from eclecticiq/postgres-checks. [erwin-eiq]

  Add postgres checks

* Add postgres checks. [Erwin Junge]

* Merge pull request #195 from eclecticiq/pyston-pypy. [erwin-eiq]

  Add checks for pypy

* Add checks for pypy. [Erwin Junge]

* Merge pull request #194 from eclecticiq/mysql-bugfix. [erwin-eiq]

  Fix bug that broke `delete_content_blocks` when using mysql on sqlalchemy 1.3

* Fix bug that broke `delete_content_blocks` when using mysql on sqlalchemy 1.3. [Erwin Junge]

* Codestyle. [Erwin Junge]

* Merge pull request #193 from eclecticiq/tox-split-mysql-mariadb. [erwin-eiq]

  Split tox config for mysql and mariadb

* Split tox config for mysql and mariadb. [Erwin Junge]

* Merge pull request #192 from eclecticiq/tox-expansion. [erwin-eiq]

  Expand tox with sqlalchemy 1.3, 1.4 and mysql

* Expand tox with sqlalchemy 1.3, 1.4 and mysql. [Erwin Junge]

* Merge pull request #190 from eclecticiq/db-schema-diagram. [erwin-eiq]

  Add db schema diagram

* Add db schema diagram. [Erwin Junge]

* Merge pull request #185 from eclecticiq/license-update. [erwin-eiq]

  Update license for github license detection

* Update license for github license detection. [Erwin Junge]

* Merge pull request #189 from eclecticiq/remove-travis. [erwin-eiq]

  Remove travis config

* Remove travis config. [Erwin Junge]

* Merge pull request #188 from eclecticiq/improved-testing. [erwin-eiq]

  Add automated tox testing via github actions

* Add automated tox testing via github actions. [Erwin Junge]

* Update supported python versions. [Erwin Junge]

* Merge pull request #187 from eclecticiq/docker-default-data-documentation. [erwin-eiq]

  Clarify how to get default data in a default (development) docker instance

* Clarify how to get default data in a default (development) docker instance. [Erwin Junge]

* Merge pull request #186 from eclecticiq/implicit-routing. [erwin-eiq]

  Fix implicit routing in TAXII 1.1 Inboxes

* Fix implicit routing in TAXII 1.1 Inboxes. [Erwin Junge]

* Merge pull request #184 from SanyaKapoor/master. [erwin-eiq]

  Update jwt usage to pyjwt >= 2.0

  Fixes #179

* Update jwt usage to pyjwt >= 2.0. [Sanya Kapoor]

* Merge pull request #180 from eclecticiq/readme-feature-complete. [eric-eclecticiq]

  Add feature-complete note

* Update README.md. [eric-eclecticiq]

* Add feature-complete note. [eric-eclecticiq]

* Docs syntax fix. [traut]

* Alpha version bump. [traut]


## 0.2.0 (2020-06-30)

### Other

* Version bump. [traut]

* Pytest dependency bump. [traut]

* Merge pull request #172 from orsinium-forks/upgrade-gunicorn. [Sergey Polzunov]

  Upgrade gunicorn

* Upgrade gunicorn. [orsinium]

* Merge pull request #151 from orsinium/opentaxii-create-account. [Sergey Polzunov]

  Create and update account from CLI

* Update interface. [Gram]

* +upd acc. [Gram]

* Return ol' good opentaxii-create-account. [Gram]

* Merge pull request #148 from orsinium/uppercase-headers-constant. [Sergey Polzunov]

  uppercase headers constant

* Uppercase https headers. [Gram]

* Merge remote-tracking branch 'eclecticiq/master' into uppercase-headers-constant. [Gram]

* Uppercase headers constant. [Gram]

* Merge pull request #157 from orsinium/patch-1. [Sergey Polzunov]

  Specify encoding for README.md

* Specify encoding for README.md. [Gram]

* Merge pull request #158 from orsinium/env-config. [Sergey Polzunov]

  Env vars configuration

* Change configs priority. [Gram]

* Drop anyconfig. [Gram]

* Upd docs. [Gram]

* Test env vars config. [Gram]

* Simplify merging. [Gram]

* Configs merging skeleton. [Gram]

* Don't log config. [Gram]

* Merge pull request #153 from synsec/check-user-permissions. [Sergey Polzunov]

  check user can modify collection before advertising inbox service

* Check user can modify collection before advertising inbox service. [Yuri Volkov]

* Include timezone information in datetimes stored in database (#139) [Marcel Slotema]

* Allow to specify status for UNAUTHTORIZED (#149) [Gram]

* Add flake8 to travis-ci (#135) [Gram]

* Fix pylint C1801 (#147) [Gram]

* Fix pylint R1705 (#146) [Gram]

* Fix PyLint W0231 (#145) [Gram]

* Correct branch for travis badge. [Andreas Lutro]

* Remove unicode from readme. [Andreas Lutro]

* Merge pull request #119 from zentavr/mysql/message_cell_size. [Sergey Polzunov]

  Using MEDIUMBLOB instead of BLOB for the STIX messages when MySQL is being used

* Fixing compilation error: defining MYSQL_LARGE_BINARY. [Andrey Miroshnichenko]

* Update models.py. [Andrey Miroshnichenko]

* Merge pull request #3 from arcsector/master. [Andrey Miroshnichenko]

  Module-Level Constraints

* Merge branch 'mysql/message_cell_size' into master. [George]

* Using MEDIUMBLOB instead of BLOB for the STIX messages when MySQL is being used. [Andrey Miroshnichenko]

* Add module-level changes. [George]

  Also bring up to current commit.


## 0.1.12 (2019-03-06)

### Other

* Version 0.1.12. [Andreas Lutro]

* Remove unnecessary print call for token value. [Sergey Polzunov]


## 0.1.11 (2019-02-18)

### Other

* Fixes in changelog (#132) [Andreas]

  - date of 0.1.11 was wrong
  - markdown formatting instead of RST for inline monospace blocks

* Change date.now to date.today in docs config (#131) [Andreas]

* Release version 0.1.11 (#130) [Andreas]

* Merge pull request #129 from eclecticiq/fix-lxml-requirements. [Andreas]

  Add lxml to requirements, require 4.3.1 or newer

* Require more recent version of lxml. [Andreas Lutro]

* Merge pull request #128 from eclecticiq/fix-docker-incorrect-config-file. [Andreas]

  Make sure OPENTAXII_CONFIG is set in Docker setup

* Move export OPENTAXII_CONFIG to an earlier point. [Andreas Lutro]

* Make sure main process uses correct config file. [Andreas Lutro]

  closes #127

* Docker improvements (and some other minor stuff) (#123) [Andreas]

  * dockerfile improvements
    - use multi-stage builds to reduce image size
    - use python3 image
    - don't use supervisor
  * update classifiers in setup.py
  * get rid of duplicate readme files
  * update badges and links in readme

* Fix flaky tests (#126) [Andreas]

  when a collection is part of more than 1 service, the collection's
  services would be overwritten instead of added.

* Merge pull request #121 from eclecticiq/fix-travis. [Andreas]

  work on travis-ci config

* Install pytest-pythonpath. [Andreas Lutro]

* Work on travis config. [Andreas Lutro]

* Merge pull request #120 from eclecticiq/accepted-destinations-in-details. [Sergey Polzunov]

  set acceptable_destination key in status details instead of extended …

* Set acceptable_destination key in status details instead of extended headers. fix for #115. [Sergey Polzunov]

* Merge pull request #117 from zentavr/zentavr-master. [Sergey Polzunov]

  Adding an ability to pass additional parameters for sqlalchemy.create_engine() method

* Bumping Version. [Andrey Miroshnichenko]

* Adding an ability to pass additional parameters for sqlalchemy.create_engine() method. [Andrey Miroshnichenko]

* Merge pull request #111 from eclecticiq/consistent-json-logging. [Sergey Polzunov]

  TP20728 Consistent JSON logging

* Fix suggested commands to start Gunicorn, use --config. [saaj]

* Consistent JSON logging for Gunicorn via logging configuration that works with stdlib logging's and structlog's loggers. [saaj]

* Bump version to 0.1.11a1. [Sergey Polzunov]


## 0.1.10 (2018-06-03)

### Fix

* Touch up index.md link syntax. [Hannah Ward]

### Other

* Version bump to 0.1.10. [Sergey Polzunov]

* Wording in README fixed. [Sergey Polzunov]

* Fix Travis CI badge link. [Sergey Polzunov]

* Remore requires.io. [Sergey Polzunov]

* Update README files. [Sergey Polzunov]

* Update docker code and docs. [Sergey Polzunov]

* Update docs. [Sergey Polzunov]

* Move token ttl from constant into configuration. [Sergey Polzunov]

* Changing collection ids to lowercase. [Sergey Polzunov]

* Badges fix. [Sergey Polzunov]

* Add ability to delete inbox messages together with content blocks. [Sergey Polzunov]

* Merge branch 'master' of github.com:EclecticIQ/OpenTAXII. [Sergey Polzunov]

* Merge pull request #87 from ninoseki/fix-typo-in-docker.rst. [Aukjan van Belkum]

  Fixed a typo in docs/docker.rst

* Fixed a typo in docs/docker.rst. [ninoseki]

  `run` command is missing in `docs/docker.rst`#L44

* Add missing delete_collection method to persistence manager. [Sergey Polzunov]

* Accessing message_id correctly. [Sergey Polzunov]

* Fix for #61, missing message_id field. [Sergey Polzunov]

* Use largebinary instead of text in SQLDB API for content blocks and inbox message binary data. [Sergey Polzunov]

* Define proper cascades for many to many tables. [Sergey Polzunov]

* Move relevant code to avoid awkward incorrect imports. [Sergey Polzunov]

* Extend and bugfix tests. [Sergey Polzunov]

* Adjust and bugfix taxii services. [Sergey Polzunov]

* Formatting. [Sergey Polzunov]

* Verify access to collection only if collection found. [Sergey Polzunov]

* Rename anonymous use obj for clarity. [Sergey Polzunov]

* Add repr for Account to simply debug. [Sergey Polzunov]

* Add missing is_admin field update. [Sergey Polzunov]

* Move helper functions into utils module. [Sergey Polzunov]

* Correct access level names. [Sergey Polzunov]

* Fix for an incorrect func name. [Sergey Polzunov]

* Merge pull request #86 from EclecticIQ/opentaxii-0.1.10. [Sergey Polzunov]

  Opentaxii 0.1.10 work-in-progress

* Adjust tests for new configuration options. [Sergey Polzunov]

* Drop python27 from testing. [Sergey Polzunov]

* Add ipdb to dev requirements. [Sergey Polzunov]

* Introduce new configuration options and per-collection authorization in the logic. [Sergey Polzunov]

* Additional configuration options in defaults. [Sergey Polzunov]

* Extend APIs with missing CRUD methods. Docs are still missing. [Sergey Polzunov]

* Merge services/collections/accounts configuration into one data configuration file. [Sergey Polzunov]

* Add requirements badge. [Hector Reyes Aleman]

* Update README.md. [Hector R]

  remove requirements test badges

* Update README.md. [Hector R]

  Add dependencies and requirements (both the same) badges for testing

* Merge pull request #74 from FloatingGhost/master. [Sergey Polzunov]

  fix: Touch up index.md link syntax

* Bumping master version. [Sergey Polzunov]


## 0.1.9 (2017-06-19)

### Other

* Simplifying changes line about dependencies. [Sergey Polzunov]

* Reverd structlog upgrade. [Sergey Polzunov]

* Revert some dependencies to be more conservative. [Sergey Polzunov]

* Bumping version to 0.1.9. [Sergey Polzunov]

* Bumping to 0.1.9 and updating changelog. [Sergey Polzunov]

* Dropping ipdb because breaks travis-ci :( [Sergey Polzunov]

* Use py36 instead of py35 in tests. [Sergey Polzunov]

* Upgrade dependencies. [Sergey Polzunov]

* Merge pull request #66 from chorsley/patch-3. [Sergey Polzunov]

  Fix #56

* Fix #56. [Chris Horsley]

  Fixes API call as per https://github.com/EclecticIQ/OpenTAXII/issues/56.

* Merge pull request #65 from chorsley/patch-2. [Sergey Polzunov]

  Split host and port args in taxii-poll usage doc

* Split host and port args in taxii-poll usage doc. [Chris Horsley]

  taxii-poll appears to need --host and --port to be separate args.

* Merge branch 'master' of github.com:EclecticIQ/OpenTAXII. [Sergey Polzunov]

* Merge pull request #62 from bjigmp/master. [Sergey Polzunov]

  Fixed anyconfig exception while loading of configuration files

* Fixed anyconfig exception while loading of configuration files. [Vladimir Sh]

  OpenTAXII uses anyconfig to parse configiration files for creating
  services and collections. OpenTAXII expects to get list-like object
  from anyconfig. But anyconfig is designed to return dict-like
  object. So latest version of anyconfig raises exception
  "ValueError" when parses examples of configuration files.
  So fixed loading of configuration files and 2 files from examples

* Issue with anyconfig was fixed, so we can use latest version again. [Sergey Polzunov]

* Use strict dependency on anyconf==0.5.0 for now because latest one does not work. [Sergey Polzunov]

* Set theme jekyll-theme-minimal. [Rutger Prins]

* Trunk version bump. [Sergey Polzunov]


## 0.1.8 (2017-02-21)

### Other

* Version bump. [Sergey Polzunov]

* Prepare docs for new stable version. [Sergey Polzunov]

* Extend configuration documentation. [Sergey Polzunov]

* Lowercase adress before checking if schema is inside. #22. [Sergey Polzunov]

* Add a comment to configure_libtaxii_xml_parser function. [Sergey Polzunov]

* Commit fix. [Sergey Polzunov]

* Make huge_trees support in XML parser configurable and enabled by default. [Sergey Polzunov]

* Use String with fixed length instead of Text for indexed fields. [Sergey Polzunov]

* Proper trunk version. [Sergey Polzunov]

* Use py35 for tests. [Sergey Polzunov]

* Stype fix. [Sergey Polzunov]

* Use strings of specific length + style tweaks. [Sergey Polzunov]


## 0.1.7 (2016-10-18)

### Other

* Latest stable release bump. [Sergey Polzunov]

* 0.1.7 changes. [Sergey Polzunov]

* Version bump. [Sergey Polzunov]

* Adjust coverage and tox settings. [Sergey Polzunov]

* Use >= version check operators for all deps. [Wouter Bolsterlee]

  …to avoid clashes with other code bases using opentaxii as a library.
  libraries should not pin deps.

* Setting context before requests and init_app call for apis. [Sergey Polzunov]

* Updated spacing. [Code 040]

* Added production config doc. [Code 040]

* Trunk version bump. [Sergey Polzunov]


## 0.1.6 (2016-06-01)

### Other

* Doc tweaks. [Sergey Polzunov]

* Latest version update. [Sergey Polzunov]

* Delete content blocks cli command, related to #45. [Sergey Polzunov]

* Docs tweak about py3.4. [Sergey Polzunov]

* Now we support 3.4 as well. [Sergey Polzunov]

* Merge pull request #46 from EclecticIQ/sqlalchemy-scope-fix. [Sergey Polzunov]

  Sqlalchemy scope fix

* Link text tweak. [Sergey Polzunov]

* Py3 compatibility and flake8 style compatibility. [Sergey Polzunov]

* Style changes. [Sergey Polzunov]

* Proper session handling in sql db helper. [Sergey Polzunov]

* Small changes. [Sergey Polzunov]

* Renaming containers. [Sergey Polzunov]

* Finally replace all Intelworks references by EclecticIQ. [Sergey Polzunov]

* Bumping version to trunk. [Sergey Polzunov]


## 0.1.5 (2016-03-15)

### Other

* Version bump. [Sergey Polzunov]

* It is possible there is no inbox message. [Sergey Polzunov]

* Readme tweak. [Sergey Polzunov]

* Trunk version bump. [Sergey Polzunov]


## 0.1.4 (2016-02-25)

### Other

* Doc changes. [Sergey Polzunov]

* Minor version bump. [Sergey Polzunov]

* Remove hardcoded dependencies in setup.py. [Sergey Polzunov]


## 0.1.3 (2016-02-25)

### Other

* Phrasing. [Sergey Polzunov]

* Unnecessary safe_str_cmp import removed. [Sergey Polzunov]

* Style and typo fix. [Sergey Polzunov]

* Removing bcrypt as a dependency. [Sergey Polzunov]

* Version bump and documentation fixes. [Sergey Polzunov]

* Adjusting code for anyconfig api changes. [Sergey Polzunov]

* Pinning all dependencies. [Sergey Polzunov]

* Docker file fix. [Sergey Polzunov]

* Again, it is EclecticIQ, not Intelworks. [Sergey Polzunov]

* Updating license file with EclecticIQ and 2016. [Sergey Polzunov]

* Style change. [Sergey Polzunov]

* Replacing Intelworks with EclecticIQ. [Sergey Polzunov]

* Ease up pytz dependency. [Sergey Polzunov]

* If not token returned from authenticate method, raise UnauthorizedException. [Sergey Polzunov]

* Set volume to 0 if none specified. used in calculation downstream. [Sergey Polzunov]

* Wording. [Sergey Polzunov]

* Latest release. [Sergey Polzunov]

* Renaming news to changes. [Sergey Polzunov]

* Docs sidebar improvement. [Sergey Polzunov]

* Merge pull request #37 from Intelworks/model-changes. [Sergey Polzunov]

  theme change

* Start using new docs theme. [Sergey Polzunov]

* Merge pull request #36 from Intelworks/docker_changes. [Sergey Polzunov]

  Updated Docker to allow for different DB for Authentication.

* Updated Docker to allow for different DB for Authentication. Added sample Makefile Updated docker compose example to match extra DB. [Code 040]

* Merge pull request #35 from Intelworks/model-changes. [code040]

  Change in Persistence SQL models

* Do not store inbox message if configuration flag is false. [Sergey Polzunov]

* Replace string with text where possible, remove string limit, add indixes. [Sergey Polzunov]

* Merge branch 'master' of github.com:Intelworks/OpenTAXII. [Sergey Polzunov]

* Merge pull request #34 from Intelworks/update_date_range_query. [Sergey Polzunov]

  Update date range query

* Whoops .. [Code 040]

* Changed the date range filtering on timestamp_label instead of date_created. [Code 040]

* Source is a bash command not a shell one. [Sergey Polzunov]

* Small fixes. [Sergey Polzunov]

* Merge pull request #32 from Intelworks/count-optimization. [Sergey Polzunov]

  Count optimization

* Styling fixes. [Sergey Polzunov]

* Style tweaks. [Sergey Polzunov]

* Get volume directly from collection. [Sergey Polzunov]

* Special field for Collection.volume. [Sergey Polzunov]

* Optimize total count. [Sergey Polzunov]

* Aligning style with PEP8. [Sergey Polzunov]

* Ability to run selected tests. [Sergey Polzunov]

* Style fixes. [Sergey Polzunov]

* Skip when no content bindings specified. [Sergey Polzunov]

* Ordering content blocks by default. [Sergey Polzunov]

* Trunk version bump to 0.1.3a1. [Sergey Polzunov]

* Docker docs styling. [Sergey Polzunov]

* Doc styling. [Sergey Polzunov]

* Old code referenced. [Sergey Polzunov]

* Mentioning docker folder in docs. [Sergey Polzunov]

* Identation fix. [Sergey Polzunov]

* Fixing Docker documentation headers level. [Sergey Polzunov]


## 0.1.2 (2015-07-24)

### Other

* Version bump to 0.1.2. [Sergey Polzunov]

* Adding health check and Cabby JWT support info into docs. [Sergey Polzunov]

* Wording. [Sergey Polzunov]

* Merge branch 'master' of github.com:Intelworks/OpenTAXII. [Sergey Polzunov]

* Merge pull request #31 from Intelworks/adding_health_check. [Sergey Polzunov]

  Adding a health check to the Server.

* Moved health check into the 'management' module. [Code 040]

* Adding a health check to the Server. For now just to verify 'aliveness' using 'GET' [Code 040]

* Accept only headers with basic or bearer. [Sergey Polzunov]

* Basic auth support can be disabled in config file. [Sergey Polzunov]

* Style tweak. [Sergey Polzunov]

* Adding logging and style tweaks. [Sergey Polzunov]

* Merge pull request #30 from Intelworks/service-to-collection-uniquness. [Sergey Polzunov]

  prevent cli from creating multiple collections with the same name

* Prevent cli from creating multiple collections with the same name. [Sergey Polzunov]

* Merge pull request #29 from Intelworks/add-content-block-optimization. [code040]

  removing leftovers after create_server refactoring

* Removing leftovers after create_server refactoring. [Sergey Polzunov]

* Merge pull request #28 from Intelworks/add-content-block-optimization. [Sergey Polzunov]

  Add content block query optimization

* Improving content block query, limit default is None instead of 10. [Sergey Polzunov]

* Style. [Sergey Polzunov]

* No hardcoded default for limit. [Sergey Polzunov]

* Merge pull request #27 from Intelworks/add-content-block-optimization. [Sergey Polzunov]

  optimizing performance of attaching content block to collections

* Lazy relationship. [Sergey Polzunov]

* Optimizing performance of attaching content block to collection. [Sergey Polzunov]

* Merge branch 'master' of github.com:Intelworks/OpenTAXII. [Sergey Polzunov]

* Merge pull request #26 from Intelworks/basic_auth_support. [Sergey Polzunov]

  Basic auth support

* Merge branch 'basic_auth_support' of github.com:Intelworks/OpenTAXII into basic_auth_support. [Sergey Polzunov]

* Adding basic auth processing. [Sergey Polzunov]

* Extending docs. [Sergey Polzunov]

* Documentation improvements. [Sergey Polzunov]

* Adding basic auth processing. [Sergey Polzunov]

* Extending docs. [Sergey Polzunov]

* Documentation improvements. [Sergey Polzunov]

* Readme formatting. [Sergey Polzunov]

* Merge pull request #25 from Intelworks/dynamic-domain-name. [Sergey Polzunov]

  Dynamic domain name

* Fixing references in tests. [Sergey Polzunov]

* Making domain dynamic and refactoring TAXII server initiation code. [Sergey Polzunov]

* Merge pull request #24 from Intelworks/add_docker. [code040]

  Updates to Supervisord config bug fixes..

* Merge branch 'master' into add_docker. [Code 040]

  * master:

* Merge pull request #21 from Intelworks/fix_libtaxii_type_conflict. [Sergey Polzunov]

  fixed record count to be an integer temporarily, until libtaxii is fi…

* Merge remote-tracking branch 'origin/fix_libtaxii_type_conflict' into add_docker. [Code 040]

  * origin/fix_libtaxii_type_conflict:
    two more workarounds...
    Added workaround for result_part_number.
    fixed record count to be an integer temporarily, until libtaxii is fixed and handles long as well

  # Conflicts:
  #	opentaxii/taxii/services/handlers/poll_request_handlers.py

* Two more workarounds... [Code 040]

* Added workaround for result_part_number. [Code 040]

* Fixed record count to be an integer temporarily, until libtaxii is fixed and handles long as well. [Code 040]

* Merge remote-tracking branch 'origin/master' into add_docker. [Code 040]

  * origin/master:
    Restored the orginal README
    Updated documentation to MD format

* Merge pull request #23 from Intelworks/move_docs. [Sergey Polzunov]

  Move docs

* Restored the orginal README. [Code 040]

* Updated documentation to MD format. [Code 040]

* Merge pull request #20 from Intelworks/add_docker. [Sergey Polzunov]

  Added example dockerfile for using MySQL as datastore and updated doc…

* Fixed entrypoint.s in terms of configuration for commands Also updated supervisord.conf to put logging to the stdout for docker to pick up. Allows you to arrange logging centrally on the docker host, not at the container level. [Code 040]

* Fixed record count to be an integer temporarily, until libtaxii is fixed and handles long as well. [Code 040]

* Changed default database to the Supported PostgreSQL 9.4, and made the default dockerfile more 'configurable'. Extending only needed in special cases. [Code 040]

* Added example dockerfile for using MySQL as datastore and updated documentation. [Code 040]

* No reason to cast service id to string. [Sergey Polzunov]

* Return None if can not decode a token. [Sergey Polzunov]

* Management blueprint name fix. [Sergey Polzunov]

* Proper trunk version. [Sergey Polzunov]

* Missing code block. [Sergey Polzunov]

* Trunk version bump. [Sergey Polzunov]


## 0.1.1 (2015-04-08)

### Other

* New release version. [Sergey Polzunov]

* Fixing doc text. [Sergey Polzunov]

* Renaming venv. [Sergey Polzunov]

* Renaming venv in docs, adding a note about access control. [Sergey Polzunov]

* Merge. [Sergey Polzunov]

* Changed location SQLite remark. [Raymon van der Velde]

* SQLite. [Raymon van der Velde]

  Changed remark about SQLite

* Minor changes. [Raymon van der Velde]

  through conversation with Sergey

* Initial review. [Raymon van der Velde]

  Review of initial OpenTAXII documentation

* Style tweak. [Sergey Polzunov]

* Using root alias for root logger. [Sergey Polzunov]

* Adding note about authorization to docs. [Sergey Polzunov]

* Merge pull request #17 from Intelworks/adding-version-auto-discovery-support. [Sergey Polzunov]

  Adding version auto discovery support

* Use constant. [Sergey Polzunov]

* Code cleanup. [Sergey Polzunov]

* Adding support for OPTIONS requests. [Sergey Polzunov]

* Merge pull request #16 from Intelworks/adding-authorization-capabilities. [Sergey Polzunov]

  Adding authorization capabilities

* Adding server level exceptions. [Sergey Polzunov]

* Getting account if token is specified. [Sergey Polzunov]

* Details field added to Account. [Sergey Polzunov]

* Using root as alias for root logger. [Sergey Polzunov]

* Adding thread local variable context. [Sergey Polzunov]

* Trunk version. [Sergey Polzunov]


## 0.1.0 (2015-03-31)

### Other

* News updated. [Sergey Polzunov]

* Version bump. [Sergey Polzunov]

* Defaul domain changed. [Sergey Polzunov]

* Tweaking examples. [Sergey Polzunov]

* Removing collection-A from inbox_a because inbox_a does not accept destinations. [Sergey Polzunov]

* Using localhost:9000 as default domain. [Sergey Polzunov]

* Version bump. [Sergey Polzunov]

* Typo. [Sergey Polzunov]

* Wording. [Sergey Polzunov]

* Adding authentication documentation page. [Sergey Polzunov]

* Tiny fix. [Sergey Polzunov]

* Wording. [Sergey Polzunov]

* Path fix. [Sergey Polzunov]

* Fixing hooks example. [Sergey Polzunov]

* Fixing links in docs. [Sergey Polzunov]

* Additional line in installation fox. [Sergey Polzunov]

* Doc style fix. [Sergey Polzunov]

* Code style fix. [Sergey Polzunov]

* Style tweak. [Sergey Polzunov]

* Cleaning up. [Sergey Polzunov]

* Conflict fix. [Sergey Polzunov]

* Adding module doc. [Sergey Polzunov]

* Adding docs. [Sergey Polzunov]

* Fixing tests and adding tests for not available services/collections. [Sergey Polzunov]

* Adding version. [Sergey Polzunov]

* Fixing examples. [Sergey Polzunov]

* Multiple code fixes while writing docs. [Sergey Polzunov]

* Update index.rst. [Raymon]

* Cleaning up get_services call. [Sergey Polzunov]

* Set protocol bindings for services in the example config. [Sergey Polzunov]

* Removing prints. [Sergey Polzunov]

* Merge pull request #14 from Intelworks/making-services-dynamic. [Sergey Polzunov]

  Making services dynamic

* Removing unnecessary lines. [Sergey Polzunov]

* Fixing tests. [Sergey Polzunov]

* Making services fully dynamic. [Sergey Polzunov]

* Libtaxii dependency fix. [Sergey Polzunov]

* Sorting out dependencies. [Sergey Polzunov]

* Updating docs. [Sergey Polzunov]

* Check if handlers are present. [Sergey Polzunov]

* Fixing config, removing unused import. [Sergey Polzunov]

* Fixing example script. [Sergey Polzunov]

* Excluding cli module from coverage calculations. [Sergey Polzunov]

* Multiple fixes, renamings. [Sergey Polzunov]

* Refactoring services-from-object logic to align with platform api. [Sergey Polzunov]

* Dev runner should use logging levels from config file. [Sergey Polzunov]

* Removing print. [Sergey Polzunov]

* Removing hooks module. [Sergey Polzunov]

* Unnecessary import. [Sergey Polzunov]

* Fixing create_services_from_object calls from tests. [Sergey Polzunov]

* Merge branch 'master' of github.com:Intelworks/OpenTAXII. [Sergey Polzunov]

* Updated release date. [chipi]

* Merge pull request #13 from Intelworks/use-constant-time-string-comparison-for-auth. [Sergey Polzunov]

  Use constant time string comparison for password checking

* Use Werkzeug's safe_str_cmp() instead of hmac.compare_digest() [Wouter Bolsterlee]

  Werkzeug will use the latter on Python >2.7.7, and provides a fallback
  for older Python versions.

* Use constant time string comparison for password checking. [Wouter Bolsterlee]

* Adding example configurations. [Sergey Polzunov]

* Style clean up and bugfixing. [Sergey Polzunov]

* Adding endpoints. [Sergey Polzunov]

* Small message signature fix. [Sergey Polzunov]

* Adding new endpoints. [Sergey Polzunov]

* Cleaning up messy code and serices configuration. [Sergey Polzunov]

* Merge. [Sergey Polzunov]

* Adding coverage. [Sergey Polzunov]

* Dummy push. [Sergey Polzunov]

* Reverting py.test call. [Sergey Polzunov]

* Reverting pytest.ini. [Sergey Polzunov]

* Missing tox dependency. [Sergey Polzunov]

* Dummy push. [Sergey Polzunov]

* New dependencies. [Sergey Polzunov]

* Add coveralls integration. [chipi]

* Update landscape.io badge. [chipi]

* Initial Travis configuration. [chipi]

* Fix docs badge. [chipi]

* Adding read the docs badge. [chipi]

* Update docs and add license. [chipi]

* Update requirements.txt. [Sergey Polzunov]

* Updating docs, adding tox config. [Sergey Polzunov]

* New runner. [Sergey Polzunov]

* New dependencies. [Sergey Polzunov]

* Adding tests. [Sergey Polzunov]

* Cleaning up and renaming. [Sergey Polzunov]

* Adding first cli method. [Sergey Polzunov]

* Adding auth API. [Sergey Polzunov]

* Adding auth manager dummy and refactoring naming. [Sergey Polzunov]

* Update pypi badges. [chipi]

* Update pypi badges. [chipi]

* Adding coveralls.io badge. [chipi]

* Fix Travis badge. [chipi]

* Add coveralls integration. [chipi]

* Update landscape.io badge. [chipi]

* Initial Travis configuration. [chipi]

* Fix docs badge. [chipi]

* Adding read the docs badge. [chipi]

* Update docs and add license. [chipi]

* Update requirements.txt. [Sergey Polzunov]

* Fixing subscription logic, adding get_subscriptions to API, style tweaks. [Sergey Polzunov]

* Renaming constant, using utcnow instead of now. [Sergey Polzunov]

* Merge pull request #10 from Intelworks/api-refactoring. [Sergey Polzunov]

  API refactoring

* Name change. [Sergey Polzunov]

* Adding generated docs, first iteration. [Sergey Polzunov]

* Renaming modules, adapting code to API changes. [Sergey Polzunov]

* Fixing tests. [Sergey Polzunov]

* Renaming and cleaning up persistence API. [Sergey Polzunov]

* Naming data manager API tweaks. [Sergey Polzunov]

* Merge pull request #9 from Intelworks/subscription-service. [Sergey Polzunov]

  Subscription service

* Adding subscription service tests. [Sergey Polzunov]

* Adding subscribe service logic. [Sergey Polzunov]

* Adding subscription entity; moving converters to taxii_server.taxii level; tweaking server a bit. [Sergey Polzunov]

* Adding subscription model and changing API. [Sergey Polzunov]

* Merge pull request #8 from Intelworks/adding-poll-fulfilment-request-logic. [Sergey Polzunov]

  Adding poll fulfilment request logic

* Adding poll fulfilment request tests. [Sergey Polzunov]

* Adding poll fulfilment request handler. [Sergey Polzunov]

* Adding result set models/entities. [Sergey Polzunov]

* Adding logs, fixing typos. [Sergey Polzunov]

* Adding missing methods to collection management. [Sergey Polzunov]

* Missing dependencies. [Sergey Polzunov]

* Missing requirement. [Sergey Polzunov]

* Missing dependencies. [Sergey Polzunov]

* Merge pull request #7 from Intelworks/adding-polling-service. [Sergey Polzunov]

  tweaking logging

* Tweaking logging. [Sergey Polzunov]

* Merge pull request #6 from Intelworks/adding-polling-service. [Sergey Polzunov]

  Adding polling service

* Fixing tests. [Sergey Polzunov]

* Missing pieces for poll service. [Sergey Polzunov]

* Adding poll service. [Sergey Polzunov]

* Adding missing models and refactoring API. [Sergey Polzunov]

* Merge pull request #5 from Intelworks/adding-collection-management. [Sergey Polzunov]

  Adding collection management

* Adding collection management tests. [Sergey Polzunov]

* Data manager renaming. [Sergey Polzunov]

* Adding collection management service related code. [Sergey Polzunov]

* Refactoring Collection entity, adding data manager and API methods. [Sergey Polzunov]

* Cleaning up server configuration. [Sergey Polzunov]

* Removing outdated files. [Sergey Polzunov]

* Merge pull request #2 from Intelworks/adding-tests. [Sergey Polzunov]

  I'm going to merge/close that one and carry on with implementation

* Log message formatting. [Sergey Polzunov]

* Proper way of adding error handlers. [Sergey Polzunov]

* Maxsplit added. [Sergey Polzunov]

* Using isinstance instead of type() [Sergey Polzunov]

* Removing unnecessary code. depending on intelworks-common for now. [Sergey Polzunov]

* Adding tests. [Sergey Polzunov]

* Runner simplified. [Sergey Polzunov]

* Refactoring options, flask app configuration, middleware. [Sergey Polzunov]

* Multiple refactorings and small fixes. [Sergey Polzunov]

* Moving away query handlers for now. [Sergey Polzunov]

* Moving message handlers into services subpackage, multiple fixes. [Sergey Polzunov]

* Refactoring storage layer. [Sergey Polzunov]

* Cleaning up dependencies. [Sergey Polzunov]

* Removing old logging config, adding properties to default server configuration. [Sergey Polzunov]

* Adding pytest.ini. [Sergey Polzunov]

* Setting debug level if running in dev mode. [Sergey Polzunov]

* Creating config constants. [Sergey Polzunov]

* Moving app initialization into separate module .http. [Sergey Polzunov]

* Unnecessary libtaxii link. [Sergey Polzunov]

* Tweaking setup.py and moving logging config higher up. [Sergey Polzunov]

* Finally issue with logging resolved. [Sergey Polzunov]

* Renaming README, adding MANIFEST. [Sergey Polzunov]

* Missing dependencies. [Sergey Polzunov]

* Renaming readme. [Sergey Polzunov]

* Name fix. [Sergey Polzunov]

* Fighting with flask. [Sergey Polzunov]

* Before/after requests. [Sergey Polzunov]

* No need for middleware. [Sergey Polzunov]

* Put yml files in package. [Sergey Polzunov]

* Tweak. [Sergey Polzunov]

* Logging config added. [Sergey Polzunov]

* Proper error handlers assignment. [Sergey Polzunov]

* Testing logging config. [Sergey Polzunov]

* Make stream handlers work with debug. [Sergey Polzunov]

* Tweaking logging. [Sergey Polzunov]

* Unnecessary exceptino. [Sergey Polzunov]

* Adding logging level configuration. [Sergey Polzunov]

* Adding ini files to the package. [Sergey Polzunov]

* Setup.py for taxii_server. [Sergey Polzunov]

* Moving code around in order to accomodate configuration/signaling/packaging changes. [Sergey Polzunov]

* Ini-based configuration with defaults and custom settings. [Sergey Polzunov]

* Adding proper signaling system and usage example. [Sergey Polzunov]

* Remove unncessary code and move persistence in taxii_server. [Sergey Polzunov]

* Jungling code around. [Sergey Polzunov]

* Jungling code around. [Sergey Polzunov]

* Missing imports. [Sergey Polzunov]

* Date convertation. [Sergey Polzunov]

* Content_block_entity typo. [Sergey Polzunov]

* Fix. [Sergey Polzunov]

* Using libtaxii trunk. [Sergey Polzunov]

* Logging tweak. [Sergey Polzunov]

* Default in-response-to. [Sergey Polzunov]

* Simple root view. [Sergey Polzunov]

* Unnecessary. [Sergey Polzunov]

* Copy-paste bug. [Sergey Polzunov]

* Wrond constant used. [Sergey Polzunov]

* Adding services also when not in __main__ thread. [Sergey Polzunov]

* Copy-paste bug. [Sergey Polzunov]

* Double redis. [Sergey Polzunov]

* Unnecessary settings file. [Sergey Polzunov]

* Adding missing dependencies. [Sergey Polzunov]

* Removing old files. [Sergey Polzunov]

* Changing queue message. [Sergey Polzunov]

* Adding discovery request sample. [Sergey Polzunov]

* Adopting libtaxii changes. [Sergey Polzunov]

* Structuring samples. [Sergey Polzunov]

* Useful discovery script. [Sergey Polzunov]

* Deleting old stuff. [Sergey Polzunov]

* Moving unused code out of the way; tweaking converter. [Sergey Polzunov]

* Requirements update. [Sergey Polzunov]

* Entities added, separating persistent layer from taxii logic; redis queue hook added as content block post-save; multiple refactrings. [Sergey Polzunov]

* Refactored structure. broken for now. [Sergey Polzunov]

* Adding requirements. [Sergey Polzunov]

* Initial commit. hey! [Sergey Polzunov]

* Initial commit. [Sergey Polzunov]


