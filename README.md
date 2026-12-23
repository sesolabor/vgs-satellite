<p align="center"><a href="https://www.verygoodsecurity.com/"><img src="https://vgs-public-image-storage.s3-us-west-2.amazonaws.com/vgs_zero_hero.png" width="512" alt="VGS Logo"></a></p>
<p align="center"><a href="https://www.verygoodsecurity.com/"><img src="https://vgs-public-image-storage.s3-us-west-2.amazonaws.com/vgs_satellite_sputnik.png" width="512" alt="VGS Logo"></a></p>
<p align="center"><b>@vgs/vgs-satellite</b><br/>VGS Offline integration/debugging application.</p>
<p align="center">
<a href="https://circleci.com/gh/verygoodsecurity/vgs-satellite/tree/master"><img src="https://circleci.com/gh/verygoodsecurity/vgs-satellite/tree/master.svg?style=svg" alt="circleci-test"></a>
</p>


<!-- toc -->
* [Description](#description)
* [How to start application](#how-to-start-application)
    * [Using the source code](#using-the-source-code)
    * [Using the Docker image](#using-the-docker-image)
    * [Using the Electron app](#using-the-electron-app)
* [Developer notes](#developer-notes)
    * [Python dependencies](#python-dependencies)
    * [Running tests](#running-tests)
    * [DB management](#db-management)
    * [Docker](#docker)
    * [Electron](#electron)
    * [Release process](#release-process)
<!-- tocstop -->

## Description

VGS Satellite is an application that can ease your integration with Very Good Security to achieve [Zero Data security](https://www.verygoodsecurity.com/#data-security-platform)

VGS Satellite provides:

    - Demo VGS Vault capabilities
    - Redact/reveal functionality
    - HTTP request/response payload transformer
    - Route configuration generator according to specific request
    - Route configuration editor
    - Logging
    - Man-in-the-middle proxy functionality (request intercept/replay/edit/etc)

This  application gives you an ability to run requests with your service and transform them into suitable VGS route configuration
without any need to sign up.

VGS Satellite's core depends on [mitmproxy](https://github.com/mitmproxy/mitmproxy/).
**mitmproxy** or man-in-the-middle proxy is an interactive intercepting proxy with ton of build-in functionalities and protocol support.
VGS Satellite is provided as a Open Source product under Apache License v2.0

## How to start application

### Using the source code

_Note: If you are not interested in contributing to VGS Satellite and don't need the latest (not released) changes please consider using the [Electron app](#using-the-electron-app) or [Docker image](#using-the-docker-image) (when you don't need the UI)._

Assuming you have the right versions of Python (`3.8.*`), npm (`6.14.*`) and node (`14.15.*`):
```bash
> git clone git@github.com:verygoodsecurity/vgs-satellite.git && cd vgs-satellite
vgs-satellite> npm ci
vgs-satellite> npm run start
```

After the app is up and running you can visit `localhost:1234` to start configuring your routes.

Example request to the reverse proxy:
```bash
curl http://localhost:9098/post -H "Content-type: application/json" -d '{"foo": "bar"}'
```

Example request to the forward proxy:
```bash
curl https://httpbin.org/post -k -x localhost:9099 -H "Content-type: application/json" -d '{"foo": "bar"}'
```

#### The core app

The core of the VGS Satellite is a Python app providing 3 services:

1. Reverse proxy - use it for your inbound traffic
2. Forward proxy - use it for your outbound traffic
3. Management API which is used for routes configuration and request/response examination

The Python app can be run separately as:
```bash
vgs-satellite> python app.py
```

The core app can be configured via command line arguments, environment variables or a YAML config file. You can always get available configuration parameters invoking the app with `--help` option:
```bash
vgs-satellite> python app.py --help
Usage: app.py [OPTIONS]

Options:
  --debug                         [env:SATELLITE_DEBUG] (default:False) Debug
                                  mode.

  --web-server-port INTEGER       [env:SATELLITE_API_PORT] (default:8089) API
                                  port.

  --reverse-proxy-port INTEGER    [env:SATELLITE_REVERSE_PROXY_PORT] (default:
                                  9098) Reverse proxy port.

  --forward-proxy-port INTEGER    [env:SATELLITE_FORWARD_PROXY_PORT]
                                  (default:9099) Forward proxy port.

  --config-path FILE              [env:SATELLITE_CONFIG_PATH]
                                  (default:$HOME/.vgs-satellite/config.yml)
                                  Path to the config YAML file.

  --db-path FILE                  [env:SATELLITE_DB_PATH] (default:$HOME/.vgs-
                                  satellite/db.sqlite) Path to the DB file.

  --db-url TEXT                   [env:SATELLITE_DB_URL] (default:None) DB
                                  URL, e.g.
                                  postgresql://user:password@host:5432/dbname.
                                  When provided it is used instead of a DB
                                  path from a lower-priority source. Setting
                                  both in one source is an error.

  --log-path FILE                 [env:SATELLITE_LOG_PATH] (default:None) Path
                                  to a log file.

  --silent                        [env:SATELLITE_SILENT] (default:False) Do
                                  not log into stdout.

  --volatile-aliases-ttl INTEGER  [env:VOLATILE_ALIASES_TTL] (default:3600)
                                  TTL for volatile aliases in seconds.

  --routes-path FILE              [env:SATELLITE_ROUTES_PATH] (default:None)
                                  Path to a routes config YAML file. If
                                  provided all the current  routes present in
                                  Satellite DB will be deleted.

  --public-port INTEGER           [env:SATELLITE_PUBLIC_PORT] (default:None)
                                  Turns on public mode: Satellite serves
                                  /aliases (with HTTP Basic auth), /api/* (the
                                  reverse proxy) and /healthz on this port on
                                  all interfaces. The API and reverse proxy
                                  ports listen only on 127.0.0.1, the forward
                                  proxy does not start and requests are not
                                  kept in memory.

  --max-request-size INTEGER      [env:SATELLITE_MAX_REQUEST_SIZE]
                                  (default:33554432) The largest request body,
                                  in bytes, the public port accepts. It
                                  answers 413 to a larger one on /api/*, and
                                  closes the connection with a bare 400
                                  elsewhere.

  --rate-limit-per-minute INTEGER
                                  [env:SATELLITE_RATE_LIMIT_PER_MINUTE]
                                  (default:6000) How many /api/* requests one
                                  caller may send the public port in a minute.
                                  It answers 429 to the rest.

  --api-username TEXT             [env:SATELLITE_API_USERNAME] (default:None)
                                  HTTP Basic auth username for the API in
                                  public mode.

  --api-password TEXT             [env:SATELLITE_API_PASSWORD] (default:None)
                                  HTTP Basic auth password for the API in
                                  public mode. Prefer the env variable: a
                                  command line option is visible to other
                                  users of the host.

  --upstream-url TEXT             [env:SATELLITE_UPSTREAM_URL] (default:None)
                                  Upstream of the reverse proxy. When provided
                                  it is used instead of the inbound route's
                                  destination_override_endpoint.

  --help                          Show this message and exit.
```

Command line arguments take precedence over environment variables. Environment variables take precedence over the config file.

Upon the first launch VGS Satellite directory is created. By default the directory is `$HOME/.vgs-satellite` which can be changed via environment variable `SATELLITE_DIR`. By default VGS Satellite directory is used to store the DB file (where your routes are persisted) and is a default location where the app will search for the config file. Both of these paths (DB and config) can be changed via corresponding config parameters.

#### Storing data in Postgres

By default VGS Satellite keeps routes and aliases in a SQLite file. If that file does not survive a restart (e.g. in a container without a persistent volume), point Satellite to a PostgreSQL database instead:
```bash
vgs-satellite> SATELLITE_DB_URL=postgresql://user:password@host:5432/dbname python app.py
```

The same setting is available as the `--db-url` option and the `db_url` config file parameter. The DB path and DB URL follow the same priority as every other setting: a DB path on the command line beats a DB URL in the environment or config file, and a DB URL in the environment beats a DB path in the config file. Satellite refuses to start when both are set in the same place. URLs starting with `postgres://` are accepted as well. The database must exist; Satellite creates its tables on the first start and applies migrations on later starts. Copies that start together on one PostgreSQL database take turns at this: each logs while it waits, and stops with an error after 5 minutes. The URL contains a password, so prefer the environment variable over the command line option, and keep it out of shared config files.

#### Running on one public port

Some hosts give an app a single public port. Public mode makes Satellite safe to run there:
```bash
vgs-satellite> SATELLITE_PUBLIC_PORT=8080 SATELLITE_API_USERNAME=satellite SATELLITE_API_PASSWORD=<a long random password> python app.py
```

In public mode Satellite listens on the public port, on all interfaces, and serves:

| Path | What happens |
| --- | --- |
| `/aliases` and `/aliases/*` | the API, with HTTP Basic auth |
| `/api/*` | the reverse proxy, with the path unchanged |
| `/healthz` | 200 with an empty body, no auth |
| anything else | 404 |

- Satellite refuses to start in public mode without an API username and password. It compares them in constant time.
- The API and reverse proxy ports listen only on `127.0.0.1`, and the forward proxy does not start.
- Requests are not kept once they finish, so the `/flows` page and audit logs stay empty. Logs leave out query strings, request contents and the alias in `/aliases/<alias>`.
- The reverse proxy passes the upstream's status, headers and cookies through, including every value of a repeated header, in order. When the reverse proxy does not answer, the public port returns 502.
- Satellite refuses to start when an API username or password is set without the public port, since the API checks them only in public mode.
- A path with a `.` or `..` segment, plainly or percent-encoded once or more (such as `/api/../admin` or `/api/%2e%2e/admin`), gets 400 and never reaches the upstream, which could read it as a path outside `/api/`. A backslash counts as a slash here, and what follows a `;` in a segment is ignored, as some servers do. A path that is still encoded after five decodes gets 400 too.

Public mode expects a proxy in front that ends TLS and sets `X-Forwarded-Proto` and `X-Forwarded-For`, such as Heroku's router:

- **A request that came in over plain http gets 403**, with no redirect, so a client never sends its values a second time. Satellite reads `X-Forwarded-Proto`, which can hold a value from each of several proxies, and accepts the request only if every one is `https`. Without the header, as when Satellite runs on one's own machine, it accepts the request.
- **Each caller may send `SATELLITE_RATE_LIMIT_PER_MINUTE` requests to `/api/*` a minute** (6,000 by default), counted in fixed one-minute windows. The rest get 429 with `Retry-After`. The caller is the last address in `X-Forwarded-For`, across all its lines, which the proxy adds after any the caller sent, or the connection's address without the header or when that value is not an IP address. A caller with an IPv6 address counts as its whole /64. Without a proxy in front, a caller can choose its own address, so the limit does not hold. Counts are kept in memory, per copy of Satellite, for up to 100,000 callers a minute; the callers past that share one count. `/aliases` is not counted: its password protects it.

Satellite answers these refusals once the request's body has arrived, and drops the body. An earlier answer would close the connection while the client still sends, which Heroku's router reports as a 503.

**The limits do not stop a stranger from filling the database.** Anyone can call `/api/*`, and Satellite tokenizes and stores the values in a request before the upstream sees it, whether or not the upstream then accepts it. A route that tokenizes a document must take bodies of many megabytes, so a few dozen requests within the limits can store a gigabyte. Satellite does not remove the values after the upstream refuses a request: it saves each value at once and reuses a saved value for any later request that holds the same one, so removing it could break a token another request has already passed on.

`/api/*` holds each request and its response in memory before passing them on, so it does not stream. It has these limits:

| Limit | Value | When it is passed |
| --- | --- | --- |
| Request body | `SATELLITE_MAX_REQUEST_SIZE`, 32 MiB (33,554,432 bytes) by default | 413 with a plain text message, and the connection closes. `/aliases` closes the connection with a bare 400 |
| Response body | 100 MiB (104,857,600 bytes) | 502 with a plain text message, as soon as the response passes the limit |
| Time for the upstream to answer in full | 300 seconds | 504 with a plain text message |

A client that sends a large body without first waiting for `Expect: 100-continue` may see the connection close before it reads the 413. A streamed response, such as server-sent events, long polling or a chunked download, reaches the client only once the upstream has finished it. `/api/*` does not support WebSockets or other protocol upgrades: it removes the `Upgrade` and `Connection` headers, so the upstream sees an ordinary request. Use the reverse proxy port for these where it is reachable.

**Every endpoint that reveals values must refuse callers who are not logged in.** Anyone can call `/api/*`, and Satellite does not check who they are. A route filter that reveals values in the response (an `ENRICH` filter in the `RESPONSE` phase) reveals them in every response below 400 of the endpoints it matches, whoever called, including a 3xx redirect. Satellite reveals nothing in a 4xx or 5xx response, so the upstream's own login protects the values. An endpoint that answers below 400 without a login and returns what it was sent, such as a search, a validation, a create that returns the record, or a redirect to a login page that carries the request, would give the real value of any alias to anyone who has the alias.

`SATELLITE_UPSTREAM_URL` (or `--upstream-url`, or `upstream_url` in the config file) replaces the inbound route's `destination_override_endpoint`, so one routes file works with several upstreams. It takes a scheme, host and port, without a path, and Satellite refuses to start with an invalid one. It works with public mode on or off.

**With an upstream URL set and no inbound route at all, the reverse proxy refuses every request**, on its own port and through `/api/*`, so an empty or wiped database never passes values to the upstream unredacted. It answers 503 with a JSON error whose `reason` is `No inbound routes`, sends nothing to the upstream, and logs one warning, without request data, after it starts. The routes API keeps working, so routes can still be loaded, and requests are passed on again as soon as one inbound route exists. A request that matches no filter of an existing inbound route is passed on as usual.

#### UI

VGS Satellite UI is a SPA served separately via node server (except when using the [Electron app](#electron-app)).

You can run the UI separately (assuming the core app is already started) as:
```bash
vgs-satellite> npm run serve
```

_Caveat: Although you can change the API port, UI will still try to use the default value (8089). We will fix this eventually but currently it is what it is._

### Using the Docker image
The core app (without the UI) is available as a Docker image:
```bash
docker pull verygood/satellite
```

Get help
```bash
docker run --rm verygood/satellite --help
```

Start a container
```bash
docker run --rm -v $HOME/.vgs-satellite/:/data -p 8089:8089 -p 9098:9098 -p 9099:9099 verygood/satellite
```

_Note: You can use any directory you like to mount `/data` volume - just make sure the directory exists before you start a container._

#### Simple usage example:
```bash
# put a basic YAML with an Inbound Route that redacts account_number in JSON format:
ls -lah ~/Satellite/routes.yml
-rw-r--r--@ 1 user  group   1.4K Aug  4 18:22 routes.yml

# start docker container:
docker run --rm -v /Users/user/Satellite/:/data -p 8089:8089 -p 9098:9098 -p 9099:9099 -e SATELLITE_ROUTES_PATH=/data/routes.yml -e SATELLITE_DEBUG=true verygood/satellite

# send a test request:
curl https://localhost:9098/post -k \
  -H "Content-type: application/json" \
  -d '{
    "account_number": "5438898014560229"
}'
{
  "args": {},
  "data": "{\"account_number\": \"tok_sat_RkkdtzbvTfen8iwhdQR7h3\"}",
  "files": {},
  "form": {},
  "headers": {
    "Accept": "*/*",
    "Connection": "close",
    "Content-Length": "52",
    "Content-Type": "application/json",
    "Host": "echo.apps.verygood.systems",
    "User-Agent": "curl/7.64.1"
  },
  "json": {
    "account_number": "tok_sat_RkkdtzbvTfen8iwhdQR7h3"
  },
  "origin": "91.218.73.171, 10.22.83.248",
  "url": "https://echo.apps.verygood.systems/post"
}
```

### Using the Electron app
VGS Satellite is available as an Electron app (for Linux and Mac). You can find the latest release versions of the app on the GitHub [releases page](https://github.com/verygoodsecurity/vgs-satellite/releases).

## Developer notes

### Python dependencies
Do not add Python dependencies directly to `requirements.txt`/`requirements-dev.txt`. Instead add them to `requirements.in`/`requirements-dev.in` and run:
```bash
vgs-satellite> make pin_requirements
```

If you want to upgrade Python dependencies run:
```bash
vgs-satellite> make upgrade_requirements
```

Use `requirements-dev.in` to add a dev-only dependency.

### Running tests
Unit tests for the core app can be run as:
```bash
vgs-satellite> make test
```

Before submitting a PR it is worth to run
```bash
vgs-satellite> make check
```
The above command
1. Runs the linter app over Python source code (we use flake8).
2. Runs Python unit tests.
3. Builds the Python distribution (used for the Electron app).
4. Tests the Python distribution built in the previous step.

UI tests can be run as:
```bash
vgs-satellite> npm run test
```
The above command
1. Starts both the core and UI apps.
2. Runs Cypress tests.

### DB management
Routes configuration is stored in a SQLite DB, or in PostgreSQL when `db_url` is set. For DB migrations management we use [Alembic](https://alembic.sqlalchemy.org). Migrations are applied to the DB automatically when the core app is started.

To generate a new migration run:
```bash
vgs-satellite> PYTHONPATH=. alembic revision --autogenerate -m "Describe your changes here."
```

There is a good chance that migration generated for your model changes will not work as is due to SQLite limited nature. Usually Alembic [batch operations](https://alembic.sqlalchemy.org/en/latest/batch.html) help in such situations.
Migrations must run on both SQLite and PostgreSQL. To run the tests against PostgreSQL, set `SATELLITE_TEST_DB_URL` to the URL of a database the tests may use; they create their own schemas in it. Tests that need PostgreSQL are skipped without it.

### Docker
The docker image can be built locally by running:
```bash
vgs-satellite> make docker_image
```

Publishing of the image is done via:
```bash
vgs-satellite> make docker_publish
```

### Electron
In order to ship the core as part of the Electron app we "freeze" it with [PyInstaller](https://github.com/pyinstaller/pyinstaller). To build the Python distribution run:
```bash
vgs-satellite> make dist
```

Usually PyInstaller does a good job guessing what should be included in the final distribution but sometimes some guidance is needed (see `dist` Make-target for details). It's always a good idea to test the distribution before pushing your changes:
```bash
vgs-satellite> make test_dist
```

The Electron app can be build locally by running:
```bash
vgs-satellite> npm run electron:build
```
On Mac the build process includes signing/notarizing steps which can be disabled by setting `CSC_IDENTITY_AUTO_DISCOVERY` environment variable to `false`.
```bash
vgs-satellite> CSC_IDENTITY_AUTO_DISCOVERY=false npm run electron:build
```

### Release process
Make sure `package.json` has the right `version` set - the version you're going to release. To initiate the release process run:
```
vgs-satellite> npm run release
```
This pushes a GIT-tag named after the version and triggers the release CI-job. If everything went well a draft GH-release is created and a new Docker image is pushed. Finally you can add/review release notes and publish the GH release.
