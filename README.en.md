# <img src="docs/assets/suliu.svg" width="30" height="30" alt=""> Suliu

Suliu is an open-source data platform for versioned datasets, field-level lineage and controlled delivery. With a delivery ID, authorized readers can trace the input versions, the fields that affected the result and the data the service actually sent.

[简体中文](README.md) · [Quickstart](#quickstart) · [Deployment](#run-the-server) · [Clients](#connect-a-client) · [Source map](docs/architecture.md) · [Changelog](CHANGELOG.md)

## How data moves

Direct queries can read a source slice, the version a dataset currently uses or a specific version. A published service reads from its selected release manifest. Adopting a new dataset version does not switch the release.

<picture>
  <source media="(max-width: 760px)" srcset="docs/assets/data-flow-portrait.svg">
  <img src="docs/assets/data-flow.svg" width="100%" alt="Validated source slices can be queried directly or composed into datasets. Direct queries and releases share input resolution, authorization, evaluation, disclosure checks and delivery records. Retained results can be reused. Reviewed findings and feedback can inform revisions.">
</picture>

- **Ingest.** Map source fields to a model, then validate each batch against that model. A receipt records what arrived and how much of the expected data it covers. [Ingestion and incremental sync](docs/ingress.md) · [Versions and releases](docs/contracts.md#受管数据与正式供应)
- **Compute.** Filters and join keys can affect a result even if they never appear in the output. Preview which outputs a change affects before recomputing them. [Computation](docs/computation.md) · [Maintenance](docs/operations.md#变化维护预览与历史补算)
- **Deliver.** Access depends on the caller, purpose and recipient. Trace a delivery internally or export supported field dependencies as [OpenLineage events](docs/contracts.md#单向导出-openlineage).
- **Review.** Receipt, use and impact each require separate evidence. Findings and feedback can prompt a correction. Adoption still requires checks against the base version, current permissions and quality criteria. [Feedback](docs/operations.md#交付反馈与更正) · [Profiling](docs/intelligence.md#从变化生成待核问题)

## Quickstart

With [uv](https://docs.astral.sh/uv/) installed, clone the repository and start Python. This example runs locally without a server or database.

```sh
git clone https://github.com/Lunriv/suliu.git
cd suliu
uv run --locked --no-dev --python 3.12 python
```

One row is missing from the second snapshot. Is it safe to delete it? The two counts below are the row counts declared by the source for each export.

```python
from suliu.ingress import compare_snapshots

before = [{"id": 1, "value": 8}, {"id": 2, "value": 5}]
after = [{"id": 1, "value": 9}]

changes = compare_snapshots(
    before, after, keys=("id",), previous_count=2, current_count=1
)
print(changes["absent"])   # [{'id': 2, 'value': 5}]
print(changes["removed"])  # []
```

The connector reports row 2 as absent. Only pass `authoritative=True` if the source can confirm deletions for this scope. Even then, `removed` contains proposed changes. Comparing snapshots never writes data.

## Connect a client

From the repository root, use Python 3.12+ and the standard library. Have the host supply these environment variables to the client process.

| Variable | Value |
| --- | --- |
| `SULIU_API_URL` | Application root, including any mount prefix, without `/api/v1` |
| `SULIU_API_TOKEN` | Access token without the `Bearer` prefix |
| `SULIU_DOMAIN` | Data domain |
| `SULIU_PURPOSE` | Authorized purpose |

With catalog search enabled for your identity, find up to five targets with visible decimal fields. This reads metadata only.

```python
from itertools import islice
from suliu import Client

client = Client.from_env()
matches = client.search_catalog(fieldType="decimal")
for item in islice(matches, 5):
    print(item["target"], item["matches"])
```

For HTTP clients, start with `/openapi.json` and look up `getCapabilities`. For MCP hosts, run `python -m suliu.mcp` over stdio with the same environment. The host can discover tools such as `search_catalog`, `list_fields` and `query_data` within the caller's permissions.

## Run the server

Use Python 3.12+ and PostgreSQL 15+. MinIO for file exchange, pgvector for vector search and the React workbench are optional.

Set `SULIU_DATABASE_URL` for a dedicated database. Set positive integer limits for `SULIU_MAX_REQUEST_BYTES`, `SULIU_MAX_MEMBERS`, `SULIU_MAX_RESPONSE_BYTES` and `SULIU_STATEMENT_TIMEOUT_MS`. Run the following from the repository root.

```sh
uv sync --locked --no-dev --python 3.12
uv run --no-sync python -m suliu.migrate
uv run --no-sync python -m uvicorn suliu.api:create_app --factory --lifespan on --no-access-log
```

The default factory exposes the API schema. Data endpoints return `401` until your deployment supplies an authentication callback. Grant access separately for each domain and purpose.

The detailed guides are in Chinese. Start with [deployment](docs/setup.md), [client examples](docs/connections.md), [the workbench](docs/workbench.md) or [contributing](CONTRIBUTING.md).

[![CI](https://github.com/Lunriv/suliu/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Lunriv/suliu/actions/workflows/ci.yml)

Licensed under [Apache-2.0](LICENSE). See [third-party notices](workbench/THIRD_PARTY_NOTICES.txt) for the workbench.
