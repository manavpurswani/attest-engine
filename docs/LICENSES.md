# Licences

## This engine

Apache-2.0 (see `LICENSE`). Chosen after checking that every dependency below allows
it: all are permissive (Apache, BSD, ISC, MIT, PSF) except `certifi` and the dev-only
`hypothesis`, which are MPL-2.0. MPL-2.0 is file-level copyleft: it applies to those
packages' own files, which this repository neither copies nor modifies, so it puts
no condition on this code.

## Data

The engine's licence does not cover data collected with it. Each feed's terms, the
date they were read and the pages they came from are in
`src/attest/registry/feeds.yaml`. In short, as checked on 2026-12-26:

| Feed | Terms in short | Collected? |
| --- | --- | --- |
| USGS earthquakes | US public domain, credit requested | yes |
| NASA FIRMS fires | NASA open data (CC0 unless marked); free map key | yes |
| adsb.lol aircraft | ODbL 1.0: attribution and share-alike for derived databases | yes |
| Danish Maritime Authority AIS | Danish PSI Act reuse; do not combine to identify persons | yes |
| SEC EDGAR | public; 10 requests a second, declared User-Agent | yes |
| GDELT | open with citation | registry only so far |
| FRED | open, except series marked as copyrighted by a third party | registry only so far |
| Massive Stocks Basic | personal use only; no ML training, no AI-tool access, no redistribution | only as a logged owner exception in a private book |
| OpenSky | automated use needs a written agreement | no |
| MarineCadastre AIS | CC0 stated, but use limited to "coastal and ocean planning" | no (conflicting) |
| AISStream | service closing 2026-12-31 | no |
| Stooq | personal use only, service ending 2027-01-01 | no |

The camera-count intake from the perception lab is judged per export.

Rows from restricted feeds are never committed, never served through the MCP
assistant and never used to fit a model; the code enforces each of those.

## Dependencies

Generated with `uv run pip-licenses --format=markdown --with-urls --order=license`
on 2026-12-26 from the locked environment (runtime and dev).

| Name                      | Version    | License                                            | URL                                                                                |
|---------------------------|------------|----------------------------------------------------|------------------------------------------------------------------------------------|
| sortedcontainers          | 2.4.0      | Apache 2.0; Apache Software License                | http://www.grantjenks.com/docs/sortedcontainers/                                   |
| opentelemetry-api         | 1.46.2     | Apache-2.0                                         | https://github.com/open-telemetry/opentelemetry-python/tree/main/opentelemetry-api |
| python-multipart          | 0.0.37     | Apache-2.0                                         | https://github.com/Kludex/python-multipart                                         |
| tzdata                    | 2026.6     | Apache-2.0                                         | https://github.com/python/tzdata                                                   |
| packaging                 | 26.4       | Apache-2.0 OR BSD-2-Clause                         | https://github.com/pypa/packaging                                                  |
| cryptography              | 51.0.1     | Apache-2.0 OR BSD-3-Clause                         | https://github.com/pyca/cryptography                                               |
| Pygments                  | 2.21.1     | BSD-2-Clause                                       | https://pygments.org                                                               |
| click                     | 8.5.1      | BSD-3-Clause                                       | https://github.com/pallets/click/                                                  |
| httpcore                  | 1.0.9      | BSD-3-Clause                                       | https://www.encode.io/httpcore/                                                    |
| httpcore2                 | 2.18.2     | BSD-3-Clause                                       | https://github.com/pydantic/httpx2                                                 |
| httpx                     | 0.29.0     | BSD-3-Clause                                       | https://github.com/encode/httpx                                                    |
| httpx2                    | 2.18.2     | BSD-3-Clause                                       | https://github.com/pydantic/httpx2                                                 |
| idna                      | 3.22       | BSD-3-Clause                                       | https://github.com/kjd/idna                                                        |
| pandas                    | 3.1.2      | BSD-3-Clause                                       | https://pandas.pydata.org                                                          |
| pycparser                 | 3.12       | BSD-3-Clause                                       | https://github.com/eliben/pycparser                                                |
| python-dateutil           | 4.0.0      | BSD-3-Clause                                       | https://github.com/dateutil/dateutil                                               |
| python-dotenv             | 1.2.4      | BSD-3-Clause                                       | https://github.com/theskumar/python-dotenv                                         |
| sse-starlette             | 4.0.2      | BSD-3-Clause                                       | https://github.com/sysid/sse-starlette                                             |
| starlette                 | 1.11.2     | BSD-3-Clause                                       | https://github.com/Kludex/starlette                                                |
| uvicorn                   | 0.58.0     | BSD-3-Clause                                       | https://uvicorn.dev/                                                               |
| numpy                     | 2.5.5      | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | https://numpy.org                                                                  |
| shellingham               | 1.5.4      | ISC License; ISC License (ISCL)                    | https://github.com/sarugaku/shellingham                                            |
| PyJWT                     | 2.15.1     | MIT                                                | https://github.com/jpadilla/pyjwt                                                  |
| annotated-doc             | 0.0.7      | MIT                                                | https://github.com/fastapi/annotated-doc                                           |
| annotated-types           | 0.8.0      | MIT                                                | https://github.com/annotated-types/annotated-types                                 |
| anyio                     | 4.16.0     | MIT                                                | https://anyio.readthedocs.io/en/stable/versionhistory.html                         |
| attrs                     | 26.1.0     | MIT                                                | https://www.attrs.org/en/stable/changelog.html                                     |
| iniconfig                 | 2.3.1      | MIT                                                | https://github.com/pytest-dev/iniconfig                                            |
| jsonschema                | 4.26.0     | MIT                                                | https://github.com/python-jsonschema/jsonschema                                    |
| jsonschema-specifications | 2025.9.1   | MIT                                                | https://github.com/python-jsonschema/jsonschema-specifications                     |
| pydantic                  | 2.14.4     | MIT                                                | https://github.com/pydantic/pydantic                                               |
| pydantic_core             | 2.50.5     | MIT                                                | https://github.com/pydantic                                                        |
| pytest                    | 9.2.0      | MIT                                                | https://docs.pytest.org/en/latest/                                                 |
| referencing               | 0.37.0     | MIT                                                | https://github.com/python-jsonschema/referencing                                   |
| rpds-py                   | 2026.12.2  | MIT                                                | https://github.com/crate-py/rpds                                                   |
| ruff                      | 0.17.8     | MIT                                                | https://docs.astral.sh/ruff                                                        |
| truststore                | 0.10.5     | MIT                                                | https://github.com/sethmlarson/truststore                                          |
| typer                     | 0.29.5     | MIT                                                | https://github.com/fastapi/typer                                                   |
| typing-inspection         | 0.4.5      | MIT                                                | https://github.com/pydantic/typing-inspection                                      |
| markdown-it-py            | 4.4.0      | MIT License                                        | https://github.com/executablebooks/markdown-it-py                                  |
| mdurl                     | 0.1.2      | MIT License                                        | https://github.com/executablebooks/mdurl                                           |
| cffi                      | 2.1.1      | MIT-0                                              | https://cffi.readthedocs.io/en/latest/whatsnew.html                                |
| PyYAML                    | 6.0.5      | MIT; MIT License                                   | https://pyyaml.org/                                                                |
| h11                       | 0.16.0     | MIT; MIT License                                   | https://github.com/python-hyper/h11                                                |
| mcp                       | 2.4.1      | MIT; MIT License                                   | https://modelcontextprotocol.io                                                    |
| mcp-types                 | 2.4.1      | MIT; MIT License                                   | https://modelcontextprotocol.io                                                    |
| pluggy                    | 1.7.0      | MIT; MIT License                                   | https://github.com/pytest-dev/pluggy                                               |
| rich                      | 15.0.0     | MIT; MIT License                                   | https://github.com/Textualize/rich                                                 |
| hypothesis                | 6.179.0    | MPL-2.0                                            | https://hypothesis.works                                                           |
| certifi                   | 2026.11.20 | MPL-2.0; Mozilla Public License 2.0 (MPL 2.0)      | https://github.com/certifi/python-certifi                                          |
| typing_extensions         | 4.16.0     | PSF-2.0                                            | https://github.com/python/typing_extensions                                        |
