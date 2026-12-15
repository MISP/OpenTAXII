# opentaxii-ctl

`opentaxii-ctl.py` installs and runs OpenTAXII (TAXII 2.1) on a single Debian or Ubuntu machine with systemd, such as an LXC container or a VM. It can also copy objects between that server and a remote TAXII 2.1 server.

It needs Python 3.11 or later: the system `python3` of Debian 12 and Ubuntu 24.04 or later will do. On Ubuntu 22.04 (Python 3.10), run `./setup-env.sh --python 3.12` first: uv downloads that Python, and the script runs with it. `setup-env.sh` sets up the one Python environment of the server and the script with [uv](https://docs.astral.sh/uv/): OpenTAXII from this checkout, with the versions locked in the repository's `uv.lock` (stix2, misp-libtaxii…), gunicorn, and the TAXII client misp-cabby. Every setting comes from one configuration file.

| File | Purpose |
| --- | --- |
| `opentaxii-ctl.py` | The script. It writes the server configuration and the systemd unit itself. |
| `setup-env.sh` | Sets up the Python environment of the server and both scripts with uv: `/opt/opentaxii/venv`, which `venv/` links to. `install` runs it. |
| `opentaxii-ctl.conf.example` | Every setting with its default. Copy it to `opentaxii-ctl.conf`. |
| `opentaxii-ctl.sh` | The previous Bash version, with the same commands, options and configuration file. |

`opentaxii-ctl.conf` holds passwords and tokens in plain text. It's ignored by git. Keep it next to the script, readable by root only.

The configuration file uses shell syntax: `KEY=value`, single or double quotes, `$NAME` for an earlier setting or an environment variable, `~` for a home directory (at the start of a value or after `:`), and `#` comments. The script reads it itself and refuses anything else, such as `$(…)` or an unquoted space.

## Quick start

As root, from the directory holding the script:

```sh
cp opentaxii-ctl.conf.example opentaxii-ctl.conf
chmod 600 opentaxii-ctl.conf
vi opentaxii-ctl.conf          # LOCAL_PASSWORD, REMOTE_URL, REMOTE_TOKEN, collection IDs

./opentaxii-ctl.py install     # packages, Python environment (setup-env.sh), TLS, config, service, account, API root, collection
./opentaxii-ctl.py check       # local and remote: service, TLS, credentials, collection access
./opentaxii-ctl.py sync        # copy the remote collection into the local one
```

To update, from the same directory:

```sh
git pull
./opentaxii-ctl.py install     # setup-env.sh installs the new code and versions, then the service restarts
```

`./opentaxii-ctl.py help` lists every command and option, and `./opentaxii-ctl.py COMMAND -h` the options of one command. The global options (`-c`, `-v`, `-d`, `-y`, `--curl`) go before or after the command.

The script installs:

| What | Where |
| --- | --- |
| Python environment of the server and the scripts | `/opt/opentaxii/venv` |
| Server configuration and TLS files | `/etc/opentaxii` |
| SQLite databases | `/var/lib/opentaxii` |
| systemd unit | `opentaxii.service` |
| Service account | `opentaxii` system user |

It listens on `127.0.0.1:9000` only, until `LISTEN_ADDRESS` says otherwise.

To change something, edit the config and run `install` again. It's idempotent: it keeps the token signing secret and the data, and backs up any file it replaces as `*.bak-<date>`.

## Commands

| Area | Commands |
| --- | --- |
| Install | `install`, `setup`, `collection-add` |
| Inspect | `check [local\|remote]`, `status`, `collections`, `config`, `logs [-f]` |
| Move objects | `sync`, `copy SRC DST`, `pull SRC [FILE]`, `push DST FILE` |
| Service | `start`, `stop`, `restart`, `backup` |
| Remove | `uninstall` (keeps config and data), `reinstall [--purge]`, `purge` (backs up, then deletes everything) |
| Support | `report` |

## Python environment

One Python environment serves the server and both scripts: `INSTALL_DIR/venv` (`/opt/opentaxii/venv`). `setup-env.sh` makes it with uv, from the OpenTAXII checkout that holds the script, and `venv/` next to the script links to it. `install` runs `setup-env.sh` itself; run it alone as root, after editing the configuration, to set up only the environment (for `sync` without `install`, for example).

1. Python: as root, it installs `python3` with apt-get when it's missing. `--python VERSION` (or `-p`, 3.11 to 3.15) uses `python3.X` when it's installed, and otherwise lets uv download that Python into `INSTALL_DIR/python`: `./setup-env.sh --python 3.12`. Without `--python`, an existing environment keeps its Python.
2. uv: the `uv` on the `PATH`, or else a pinned uv that it installs from PyPI in `INSTALL_DIR/uv` (with `python3-venv`).
3. Packages: `uv sync` installs OpenTAXII from the checkout with the exact versions of the repository's `uv.lock`, the ones of a development environment made with `uv sync`. It adds the `deploy` dependency group (gunicorn), the `taxii-client` group (misp-cabby, from a branch that supports Python 3.11 to 3.15), and the database driver of the configuration: PyMySQL for `mysql+pymysql`, psycopg2 for `postgresql`. `--no-client` leaves misp-cabby out (set `TAXII_CLIENT=curl`), and `--force` recreates the environment from scratch.

The server runs the code of the checkout as `setup-env.sh` last installed it, not the checkout itself: after a `git pull`, run `./opentaxii-ctl.py install`, or `./setup-env.sh` then `./opentaxii-ctl.py restart`.

`setup-env.sh` never changes `uv.lock`. To update a dependency, or misp-cabby to the latest commit of its branch, run `uv lock --upgrade-package NAME` in a checkout (it needs pypi.org and github.com) and commit `uv.lock`. `pyproject.toml` lists the dependencies and the groups.

When `venv/` exists, `opentaxii-ctl.py` restarts itself with its Python, and `opentaxii-ctl.sh` runs its Python helpers with it. Both make their TAXII requests with its misp-cabby. Without it, they run with the system `python3` and only make requests with curl.

`uninstall` and `purge` remove `INSTALL_DIR`, and the environment with it: `install` or `setup-env.sh` sets it up again.

Earlier versions kept the scripts' environment apart, in a `venv/` directory (`setup-env.sh` replaces it with the link) or in `INSTALL_DIR/client` (delete it by hand). They installed the server from the wheel of an OpenTAXII release: `OPENTAXII_VERSION`, `OPENTAXII_PACKAGE`, `GUNICORN_PACKAGE` and `EXTRA_PIP_PACKAGES` are now ignored.

## How TAXII requests are made

`check`, `collections`, `sync`, `copy`, `pull` and `push` use the TAXII 2.1 client of misp-cabby (`cabby.client21`). It checks status codes, media types and the TAXII paging rules.

When a client request fails, the script shows, in this order:

1. the client's exception;
2. what the server answered (HTTP status, `Content-Type`, error message);
3. when the server didn't answer at all, the same request repeated with curl, which gives the exact connection or TLS error (`(7) Couldn't connect`, `(60) SSL certificate problem`…);
4. a hint.

curl doesn't repeat a request the server answered (the HTTP status already says what went wrong), nor one that got no answer within `HTTP_TIMEOUT`: it would only wait as long again. For a failed POST, curl sends a GET of the collection instead, so objects aren't sent twice.

curl makes the requests itself:

- with `--curl` on the command line, or `TAXII_CLIENT=curl` in the config;
- for `http://` URLs, which misp-cabby refuses;
- for `/management/health`, which isn't a TAXII resource.

The misp-cabby of `setup-env.sh` comes from a branch that supports Python 3.11 to 3.15 (its 1.0.0 release on PyPI: 3.11 or 3.12).

When `LOCAL_COLLECTION_ID` is set, `install` and `setup` create the collection with that exact ID. The URL then stays the same after a purge and reinstall, so MISP and other clients don't need reconfiguring. OpenTAXII's own CLI can only create collections with random IDs.

For paging, interrupted transfers and rejected objects:

- `sync`, `copy` and `pull` read the source page by page and log each page's `next` token.
- If a run stops, for example after Ctrl-C or an error, the script prints the command to resume from the page that failed. Pushing the same objects twice is harmless.
- When a page gets no answer within `HTTP_TIMEOUT`, or HTTP 502, 503 or 504 from a proxy, the script asks for the same page again, up to 5 times. These failures come and go: a server failing for a moment or restarting, a page the server was too slow to load, or a kept-alive connection a firewall dropped, so the TAXII client also opens new connections first. The pause before each retry depends on the failure. After HTTP 502 or 503 (the server is down), it is 30 seconds, then 1, 2, 4 and 8 minutes: about 15 minutes in all, time for the server to restart. After HTTP 504 or no answer in time (the page was too slow), the failed request itself already waited minutes, so the script asks again at once, then after 2, 4, 8 and 16 seconds. Each retry asks for fewer objects, in case the page was too slow to load: 20% of the page limit less per retry, rounded up, but never under 10% of it (`--limit 100`: 80, 60, 40, 20, 10; never under 1). The next page goes back to the full limit. Without a limit (no `--limit`, empty `PAGE_LIMIT`), retries keep the server's default.
- OpenTAXII rejects a whole page when a single object is invalid. In that case the script retries the page one object at a time. Refused objects go to `<run log>-rejected.jsonl`, the transfer continues, and the exit code is 1. To stop at the first rejected page instead, use `--strict`.

## Incremental sync

`sync` and `copy` only ask the source for objects added since their last complete run:

- **Watermark:** after a run that read every page, the script saves the latest `X-TAXII-Date-Added-Last` the source sent. The next run sends it as `added_after`. If the source never sends that header, the script uses the server time of the first page minus 5 minutes.
- **Scope:** one watermark per source collection, destination collection and set of `--match` filters. They're files in `STATE_DIR` (`/var/lib/opentaxii-ctl` by default), readable as text.
- **When it doesn't move:** after an interrupted run, a run stopped by `--max-pages`, or a run whose `--added-after` is later than the watermark.
- **Reading everything again:** `--full` ignores the watermark, then saves a new one. Deleting the file has the same effect.
- **Safety:** if the destination collection is empty while a watermark exists (after a `purge`, or a recreated collection), the script reads everything. `purge` deletes `STATE_DIR`, `backup` saves it with the databases.
- **Refused objects:** a later run doesn't read them again unless they change at the source. To retry them, push the `-rejected.jsonl` file or run `sync --full`.

`pull` isn't incremental.

## Objects the destination refused

The script remembers, for each destination collection, the objects it refused (ID and version, in `STATE_DIR`). An accepted object leaves that list, for example after fixing it and running `push`.

By default, `sync` and `copy` still send them. With `SKIP_REFUSED=yes` in the config, or `--skip-refused` for one run, they leave them out, count them as skipped, and don't fail because of them. `--retry-refused` sends them again for one run. A new version of a refused object is always sent.

## Manifest pre-check (`--precheck`)

`--precheck` asks the destination which objects it already has (its manifest, `match[id]` lists of about 60 IDs) and sends only the others. It works with the TAXII client only. Measured against OpenTAXII on the same machine, 1,273 objects:

| Case | Without | With `--precheck` |
| --- | --- | --- |
| All objects already there (`--full` re-sync) | 1.3 s of pushes, 1,273 job rows | 1.6 s of manifest requests, no job rows |
| No object there yet | 3.0 s | 4.3 s |

The local side authenticates with HTTP Basic, and OpenTAXII checks the password hash on every request (about 60 ms). The manifest requests then cost more than the pushes they save. Bytes don't favour it either: for these objects, the manifest requests carry about 310 KB (IDs in the URLs, answers), against 507 KB of objects saved when all are already there, and added when none are.

OpenTAXII already skips objects it holds, and `opentaxii-job-cleanup` removes job rows after 24 hours. With incremental sync, routine runs hardly send any object twice anyway. In short, `--precheck` doesn't pay off with OpenTAXII as the destination.

## When something fails

The terminal shows each step and its result. Every run also writes a log file:

- **Location:** `LOG_DIR`, `/var/log/opentaxii-ctl` by default. `latest.log` points at the most recent run.
- **Contents:** the effective configuration (secrets masked), every command run with its output and exit code, and every HTTP request (`cabby:` or `curl:`) with its status, timing and size.
- **On failure:** the script prints the step that failed, the function and line, the command and its exit code. For a failed TAXII request, it also prints the client error, the server's answer, or what curl sees for the same request when there was none. When it recognises the cause, it adds a `HINT` line. Recognised causes include a wrong password, an HTTP/HTTPS mismatch, a certificate problem, a wrong collection ID, the server being down, a remote proxy giving up on a slow page, a non-TAXII answer, and an invalid STIX object.

For more detail:

| Option | Effect |
| --- | --- |
| `-v` | Also shows the output of `apt`, `pip`, `systemctl` and the HTTP details in the terminal. |
| `-d` | Writes every call of a script function, with its arguments and a timestamp, to `<run log>.trace`, and logs HTTP response headers and bodies. |

To get help, run `./opentaxii-ctl.py report` and send the file it prints. The report bundles:

- system information;
- the configuration;
- the generated server config and unit;
- the service state and the last 300 journal lines;
- a fresh `check`;
- the last runs' logs and traces.

Values of `LOCAL_PASSWORD`, `REMOTE_TOKEN`, `REMOTE_PASSWORD` and the token signing secret are replaced by `***`, as are `Authorization` headers and passwords in URLs (database and proxy URLs included). `opentaxii-ctl.py` redacts its trace files the same way when it writes them. Those of `opentaxii-ctl.sh` stay unredacted on the machine (mode 0600).

## Exposing the server later

1. Set `LISTEN_ADDRESS=0.0.0.0` and run `install` again.
2. Point the reverse proxy at port 9000 of the machine, with:
   - paths forwarded unchanged (OpenTAXII can't live under a sub-path);
   - a request body limit of at least `MAX_CONTENT_LENGTH`;
   - a timeout of at least `TIMEOUT`.
3. With `TLS=yes`, the proxy talks HTTPS to a self-signed certificate. Give the proxy `/etc/opentaxii/tls/cert.pem` as the CA, or set `TLS=no` if the network between proxy and server is trusted.

## Changing the script

`opentaxii-ctl.py` is a single file. Besides the commands, it runs as two helpers, which it starts itself:

- `_client`: TAXII requests through misp-cabby, with the Python of `venv/`. It reports its progress to the script as JSON lines.
- `_server`: account, API root and collection changes through OpenTAXII, with the Python of the environment, as the service user. Its source goes through standard input, because the service user may not be able to read the script.

The whole file runs under those interpreters too, all Python 3.11 or later. Import anything beyond the standard library inside the helper that needs it.

To add a command:

1. Write a `cmd_NAME(self, args)` method of the `Ctl` class, in the part it belongs to. Dashes in the command name become underscores.
2. Add its parser to `build_parser()`, with its section of `help` and `root=True` if it needs root. `help` is written from the parsers.

`Ctl` is made of one class per area: `Output` (logging: `step`, `info`, `ok`, `warn`, `die`), `Processes` (external commands: `run`), `Http` (curl), `TaxiiRequests` (`fetch` and `fetch_fail` for one resource through the client or curl, `resolve_collection`), `Checks`, `Installation`, `Transfers`, `Service` and `Report`. `LocalSide` and `RemoteSide` hold what differs between the two sides.

`sync`, `copy`, `pull` and `push` describe the transfer as a `TransferJob`, which `run_transfer()` runs the same way with misp-cabby (in the `_client` helper) and with curl (in the script). Each transport only provides a collection endpoint: `CabbyCollection` and `CurlCollection`.
