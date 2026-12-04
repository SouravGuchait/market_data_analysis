# Market Data & Trade Analytics

Minimal Django backend foundation for a multi-user market data analytics platform on 100% synthetic data.
<img width="1780" height="990" alt="image" src="https://github.com/user-attachments/assets/e79931c8-53ed-4d5c-9a7b-364e154c691b" />
<img width="1760" height="982" alt="image" src="https://github.com/user-attachments/assets/e6630f64-1ddf-4576-810c-be2653d9f6fd" />

This repository implements **Project Foundation**, **Custom User Authentication**, **Database Schema and Model Relationships**, **User Portfolio and Configuration**, the **Read Only User Audit Trail**, **Instrument Master Seeding**, **User file ingestion management**, **Universal CSV conversion / Pandas validation**, **Chunk-based Celery processing with batch persistence** **Candle aggregation with daily returns** **SMA, EMA, and MACD**  **Bollinger Bands and ATR** , **RSI and Stochastic** , **maximum drawdown**, **built-in ingestion row checks**, and **user-owned validation-rule configurations**. **Volume**, **price-action**, and **statistical indicators**.

## AWS Fargate Deployment

Verified in account `eu-north-1` (not Express Mode):
- Public URL: `http://market-data-alb-999829056.eu-north-1.elb.amazonaws.com` (HTTP only; no ACM domain yet)
- Private subnets + NAT for ECR/CloudWatch; messaging EC2 with SSM (no SSH).
- Two ECR repositories: `market-data-web` (Django, Streamlit, Celery) and `market-data-nginx`.
- Task families `market-data-web` (three containers, localhost) and `market-data-celery`.
- Cluster `market-data-cluster`, desired count 1 each, tasks in private subnets, public IP off.
- ALB `market-data-alb` → target group IP `:80` → nginx; health `/nginx-health`.
- Env vars on the task definition (no Secrets Manager). One-off `migrate --noinput` after RDS is Available.
- Celery Beat is not deployed yet, so timer-based ingestion scans do not run.
- Amazon Support couldn't resolve my domain registry via route 53 so I am using Load balancer custom domain now.

## Ingestion Management
`synthetic_market_*.csv` also copies `synthetic_market_dirty_*.csv`, which is the rejection fixture described below. Trade ids in the generator look like `ACME-2024-01-02-0000`.

Drop files into `local path`, then:

Put new files in local of S3 bucket. and pass these attributes
"storage_backends": "local"/ "s3",
"storage_prefix": "files"


Omit the body to read local files, and S3 when `S3_BUCKET` is set.
The import response lists what each backend produced, so an empty result is visible without reading logs:


### Uploading the same dates again

A second import of a file whose trade ids or daily candles are already stored does not insert those rows again.

Tick files from an earlier run are that case. Trade ids such as `ACME-2024-01-02-0000` and the rest of that series already exist, so those 2,000 rows are duplicates. `accepted_rows` stays 0, `duplicate_rows` is 2000, and the status stays `success`. The same is true for a clean daily file whose exchange, symbol, trading date, and OHLC values already match: matching candles are duplicates and the status stays `success`.

`synthetic_market_dirty_*.csv` is not a second copy of the clean file. The generator corrupts rows on purpose, and a later import of the same dates also conflicts with candles already stored. `GET /api/v1/ingestion/{id}/rejections/` then returns rows like these (`id` and `rejected_at` change per run):

```json
[
  {
    "source_row_number": 2,
    "reason_code": "PERSIST_MAPPING",
    "field_name": "",
    "error_message": "Unable to map OHLCV row."
  },
  {
    "source_row_number": 1001,
    "reason_code": "OHLC_RELATIONSHIP",
    "field_name": "ohlc",
    "error_message": "Invalid OHLC relationship."
  },
  {
    "source_row_number": 2001,
    "reason_code": "NON_NEGATIVE",
    "field_name": "volume",
    "error_message": "volume must be >= 0."
  },
  {
    "source_row_number": 4001,
    "reason_code": "PERSIST_MAPPING",
    "field_name": "",
    "error_message": "Unable to map OHLCV row."
  },
  {
    "source_row_number": 5001,
    "reason_code": "PERSIST_MAPPING",
    "field_name": "",
    "error_message": "Unable to map OHLCV row."
  },
  {
    "source_row_number": 7001,
    "reason_code": "OHLCV_CONFLICT",
    "field_name": "trading_date",
    "error_message": "Existing daily candle values conflict with the source row."
  },
  {
    "source_row_number": 8001,
    "reason_code": "OHLCV_CONFLICT",
    "field_name": "trading_date",
    "error_message": "Existing daily candle values conflict with the source row."
  },
  {
    "source_row_number": 9001,
    "reason_code": "OHLCV_CONFLICT",
    "field_name": "trading_date",
    "error_message": "Existing daily candle values conflict with the source row."
  },
  {
    "source_row_number": 10001,
    "reason_code": "EXCHANGE_INSTRUMENT_MATCH",
    "field_name": "instrument_identifier",
    "error_message": "Exchange and instrument combination was not found."
  }
]
```

On a 10,000-row dirty file those source rows are the injected faults, counted with the header line:

| Source row | Injected fault | Why it is rejected |
| --- | --- | --- |
| 2 | `volume` removed | The candle cannot be stored. `PERSIST_MAPPING`. |
| 1001 | `high` and `low` swapped | `OHLC_RELATIONSHIP`. |
| 2001 | negative `volume` | `NON_NEGATIVE`. |
| 4001 | `close` null | The candle cannot be stored. `PERSIST_MAPPING`. |
| 5001 | `volume` set to `12k` | Not a number, so the candle cannot be stored. `PERSIST_MAPPING`. |
| 7001 | `adjusted_close` blank | The date is already stored from the clean file with a different adjusted close. `OHLCV_CONFLICT`. The stored candle is kept. |
| 8001 | `low` driven negative | Same date already stored with different prices. `OHLCV_CONFLICT`. |
| 9001 | `date` shifted one day | That symbol and date already has a different candle. `OHLCV_CONFLICT`. |
| 10001 | exchange set to `ZZZZ` | No such listing. `EXCHANGE_INSTRUMENT_MATCH`. |

Other dirty rows (a broken timestamp, a malformed price, plus one exact duplicate and one conflicting duplicate appended after the last row) are rejected the same way. Retrying that ingestion does not repair them. Match daily files with `synthetic_market_clean_*.csv` so `synthetic_market_dirty_*.csv` stays in the drop folder.

To get new rows accepted, start the day after the last stored candle. `2027-11-02` is the next weekday after a candle stored on `2027-11-01`; use the next weekday after whatever date you actually have:

```bash
python scripts/generate_portfolio_market_data.py --symbols 10 --exponent 4 --ticks-per-day 100 --seed 42 --start-date 2027-11-02
```

## Pandas Engine

Every supported source (`csv`, `json`, `jsonl`, `xlsx`) is converted into bounded
CSV staging chunks before Pandas normalization. Row checks use the built-in
validators in `default_validators` for `DAILY_OHLCV` and `TICK_DATA`.

### Staging layout:

```text
{INGESTION_SYSTEM_ROOT}/
  users/<owner_pk>/staging/<ingestion_uuid>/   # or system/staging/<ingestion_uuid>/
    chunk_000001.csv
    chunk_000002.csv
    manifest.json
```
## Chunk-based Celery processing and batch persistence

`process_ingestion_file(ingestion_id)` claims one `QUEUED`/`RETRYING` ingestion,
reuses the staging/validation pipeline, and persists each chunk before the next chunk is read.

| Step | Behaviour |
| --- | --- |
| Atomic claim | Conditional DB update `QUEUED`/`RETRYING` → `PROCESSING` |
| Convert + validate | Staging CSV chunks via Feature 006 services |
| Persist valid rows | `DailyOHLCV` or `Trade` bulk inserts |
| Persist rejects | `RejectedRow` batches (conversion + validation + OHLCV conflicts) |
| Checkpoints | `IngestionBatch` unique on `(ingestion, batch_number)` |
| Finalize | `SUCCESS` / `PARTIAL_SUCCESS` / `FAILED` from counters |
| Audit | Started, completed, partial, failed, retry requested/exhausted |

Files owned by an authenticated user stop after staging when that user has no
approved validation rules for the asset type. See Feature 022.

Duplicate policy: identical OHLCV rows count as duplicates; conflicting OHLCV
values become rejections (never silent overwrite). Trade dedupe prefers
exchange trade ID, then sequence number, then a SHA-256 fallback key. Empty
readable files finalize as `SUCCESS`. After successful tick persistence
(`accepted_rows > 0`), Feature 008 schedules candle aggregation via
`transaction.on_commit()`.

## Candle aggregation and daily returns

Aggregates persisted `Trade` rows into timeframe candles and
exposes daily simple/log returns from imported `DailyOHLCV` records.

Trade-derived candles are stored in `Candle` and remain separate from imported
`DailyOHLCV`. Aggregation never overwrites `DailyOHLCV`. Daily analytics use
`DailyOHLCV`; the candle API may also expose trade-derived `1d` candles and
labels them with `"source": "trade_derived_candle"`.

Supported timeframes: `1m`, `5m`, `15m`, `30m`, `1h`, `1d`.

- Intraday buckets use fixed UTC intervals.
- Daily buckets use midnight-to-midnight in `Exchange.timezone` (local calendar
  day, not exchange session hours).
- Empty intervals are omitted.
- Candle volume is a Decimal sum of `Trade.quantity`.
- Same-timestamp open/close ordering: `event_timestamp`, non-null
  `sequence_number` first, then `sequence_number`, then trade `id`.
- Aggregation recomputes affected buckets from trades (idempotent; late trades
  update existing candles and bump `aggregation_version`).

Common filters (where applicable): `instrument_id`, or natural keys
`instrument_symbol` / `instrument_name` (optionally with `exchange_code` /
`exchange_id` when the name or symbol is ambiguous), `portfolio_id` (ownership
enforced), `timeframe`, date/time range. Do not send `instrument_id` together
with symbol/name. Returns also accept `return_type=simple|log` (default
`simple`).

Candle and aggregation collection/detail responses use the standard success
envelope. The returns endpoint returns the same envelope via Django
`JsonResponse`. Pagination for candles nests `count` / `next` / `previous` /
`results` inside `data`.

#### Manual aggregation
Identify the instrument with **one of** `instrument_id`, `instrument_symbol`,
or `instrument_name`, plus `exchange_code` or `exchange_id`. Do not put a name
into `instrument_id` (that field is an integer only).

Supported `timeframes` values: `1m`, `5m`, `15m`, `30m`, `1h`, `1d`. Omit
`timeframes` to aggregate all of them. Response is `202 Accepted` with a
persisted `AggregationRun` id.

By name, one-minute candles only:

```json
{
  "instrument_name": "Glaxo Robotics",
  "exchange_code": "XNYS",
  "timeframes": ["1m"],
  "range_start": "2024-01-01T00:00:00Z",
  "range_end": "2024-01-03T00:00:00Z"
}
```

By symbol, five-minute candles:

```json
{
  "instrument_symbol": "ACME",
  "exchange_code": "XNYS",
  "timeframes": ["5m"],
  "range_start": "2024-01-01T00:00:00Z",
  "range_end": "2024-01-03T00:00:00Z"
}
```

Intraday mix (`15m` + `30m` + `1h`):

```json
{
  "instrument_name": "Glaxo Robotics",
  "exchange_code": "XNYS",
  "timeframes": ["15m", "30m", "1h"],
  "range_start": "2024-01-01T00:00:00Z",
  "range_end": "2024-01-03T00:00:00Z"
}
```

Daily candles only:

```json
{
  "instrument_symbol": "ACME",
  "exchange_code": "XNYS",
  "timeframes": ["1d"],
  "range_start": "2024-01-01T00:00:00Z",
  "range_end": "2024-01-10T00:00:00Z"
}
```

All supported timeframes (omit the field, or send the full list):

```json
{
  "instrument_name": "Glaxo Robotics",
  "exchange_code": "XNYS",
  "timeframes": ["1m", "5m", "15m", "30m", "1h", "1d"],
  "range_start": "2024-01-01T00:00:00Z",
  "range_end": "2024-01-03T00:00:00Z"
}
```

Dispatch failures are stored as `dispatch_failed` and are retryable. Manual runs
audit the requesting user; ingestion-triggered runs use system attribution.

## Trend indicators (SMA, EMA, MACD)

Calculates SMA, EMA, and MACD from persisted trade-derived `Candle` closes.
Imported `DailyOHLCV` remains the source for daily returns
and is not used here. Indicators are computed on each read, so a candle corrected
by a late tick is reflected on the next request. Values are not stored.

`timeframe` is required (`1m`, `5m`, `15m`, `30m`, `1h`, `1d`). One request uses
one timeframe. `start` and `end` are timezone-aware event times. When both are
sent, `end` must be on or after `start` and the span must not exceed 3,660 days.
A single response reads at most 10,000 in-range candles.

SMA and EMA accept `window` from 2 through 500. The default is 20. MACD accepts
`fast_period`, `slow_period`, and `signal_period` in that same range. Defaults
are 12, 26, and 9, and the fast period must be shorter than the slow period.
`include_incomplete` defaults to false, so open candles are left out of both the
result and the warm-up window. Set it to `true` to include them.

Warm-up values are JSON `null`. They are not zero. When `start` is set, earlier
candles are used only as calculation context and are omitted from `results`.
SMA/EMA output is a price. MACD output is a price difference. Presentation uses
IEEE-754 floats; intermediate formula steps are not rounded to a fixed number of
decimals. These GET requests are not audit events.

## Volatility indicators (Bollinger Bands, ATR)

Calculates Bollinger Bands and ATR from trade-derived `Candle` rows
(including `1d`), compute-on-read like SMA, EMA, and MACD. Population standard deviation
(`ddof=0`) is used for Bollinger bands. ATR seeds as the mean of the first window
true ranges (first bar uses high−low when no previous close exists), then Wilder
smooths.

Shared scope filters and limits match Feature 009. Bollinger accepts `window`
(default 20) and `std_multiplier` (default 2.0, range 0.1–5.0). ATR accepts
`window` (default 14, range 2–500). Width is null when middle is zero.

## Momentum indicators (RSI, Stochastic)

Calculates RSI and Stochastic from trade-derived `Candle` rows.
RSI uses Wilder-smoothed average gain/loss with explicit zero-gain/loss handling
(100 / 0 / 50). Stochastic `%K` uses the lookback high/low range; `%D` is an SMA
of `%K`. A zero range yields null `%K`.

RSI `window` defaults to 14. Stochastic `window` defaults to 14 and
`signal_period` defaults to 3. Limits and incomplete-candle policy match SMA, EMA, and MACD.

##  Maximum drawdown

Calculates running drawdown and period maximum drawdown from imported
`DailyOHLCV` closes (adjusted close preferred when present). The running peak
starts at the first valid close in the requested period; earlier history outside
the range is not used. Drawdown is a fractional negative value (`-0.25` means
−25%). Dividends and splits are not modelled unless adjusted closes are supplied.
Trade-derived candles are not used. Ordinary GETs are not audit events.

 Purpose:
Running drawdown series and period MDD.
Combined metrics in one payload (`sma`, `returns`, `drawdown` by default).

Scope filters match daily returns (`instrument_*`, `exchange_*`, `portfolio_id`,
`start_date`, `end_date`). Each series includes per-date `value` / `peak` and a
period-level `maximum_drawdown`.


## User validation-rule configurations

Stores one validation configuration per user and asset type (`ohlcv` or `tick`), with retained versions and an auditable review lifecycle.
Users create and edit natural-language drafts. The owner can import a
constrained JSON configuration for a configuration they own, then approve or
reject it. Approved versions are immutable.

Create a draft with a natural-language description:

The manual import endpoint accepts the constrained document directly as its request body. The asset type and schema version must match the draft and server schema. Columns, operators, rule fields, and value types are checked strictly; unknown fields and implicit type coercion are rejected.

Approval and rejection do not require request bodies:

If the owner is not satisfied with the compiled document, `modify` stores a
revised description and returns the configuration to draft. It does not call
an AI service or execute the text. An open draft is edited in place. A
reviewed, rejected, failed, or approved version is kept, and a new draft
becomes current so the constrained JSON can be imported again.

All endpoints require authentication and scope configuration reads and writes
to the authenticated user's records. Configuration changes and review actions
are recorded in the user audit log.

## Project layout

```text
.
├── apps/
│   ├── accounts/          # Custom user model
│   ├── analytics/         # Candle aggregation, returns, indicators, overview
│   │   ├── services/      # Aggregation, dispatch, metrics_calculator, trend
│   │   └── tasks.py       # process_aggregation_run Celery task
│   ├── audit/             # Append-only user and system audit records
│   ├── common/            # Health, logging and middleware
│   ├── dashboard/         # Dashboard APIs
│   ├── exchanges/         # Exchange master data
│   ├── ingestion/         # Storage, discovery, converters, staging, built-in row checks
│   │   ├── converters/    # CSV/JSON/JSONL/XLSX → staging CSV chunks
│   │   ├── parsers/       # Column map, normalization, validators, chunk processor
│   │   ├── pipeline.py    # run_conversion_pipeline orchestration
│   │   └── staging.py     # Staging dirs, manifest, retention cleanup
│   ├── instruments/       # Instrument master data
│   ├── market_data/       # DailyOHLCV, Trade, and trade-derived Candle models
│   ├── portfolios/        # User-owned portfolios and instrument configuration
│   └── validation_rules/  # User-owned validation configurations and versions
├── config/
│   ├── settings/          # base, development, production, test
│   ├── celery.py
│   ├── urls.py
│   ├── asgi.py
│   └── wsgi.py
├── nginx/                 # Reverse-proxy image used on Fargate
├── streamlit_app/         # UI; calls Django at MDA_API_BASE_URL
├── .aws/                  # ECS task definition JSON
├── docs/
│   ├── AWS_CONSOLE_DEPLOYMENT.md
│   └── GENAI_API_AND_FARGATE_CONTEXT.md
├── tests/                 # Unit tests and integration tests
├── docker-compose.yml
├── docker-compose.ec2.yml # Redis + RabbitMQ on the messaging EC2
├── Dockerfile
├── manage.py
├── pytest.ini
├── ruff.toml
└── pyrightconfig.json
```

## Requirements

- Python 3.12+
- MySQL 8+
- Redis 7+
- Docker and Docker Compose (recommended for local dependencies)

## OpenAPI documentation

- Schema: `/api/schema/`
- Swagger UI: ` /api/docs/`
- ReDoc: `/api/docs/redoc/`

## Frontend security

Django CSRF middleware is enabled. `DJANGO_CSRF_TRUSTED_ORIGINS` is read from
the environment and is empty by default; add the frontend origin, including
its scheme, when cross-origin browser requests need to submit unsafe methods.
CSRF origin trust does not enable CORS.

CORS is not configured yet, so browsers cannot call this API from a different
origin. Streamlit server-side requests do not need browser CORS. For a browser
frontend, add a CORS middleware with an explicit origin allowlist. Keep that
allowlist separate from CSRF trusted origins; only enable credentialed CORS if
the frontend will use cross-origin cookies.

## Database notes

- All timestamps are timezone-aware and stored in UTC.
- Django's MySQL backend stores `DateTimeField` values with microsecond
  precision (`DATETIME(6)`).
- The default transaction isolation level is `READ COMMITTED`.
- Exchange codes are unique.
- Instrument symbols are unique within an exchange.

## Tests

Unit tests use in-memory SQLite and local-memory cache, so they need no
external services. Integration tests are excluded by default:

Integration tests use real MySQL, Redis, and RabbitMQ via
`config.settings.integration`. Start Compose `db`, `redis`, and `rabbitmq`.
The settings read from .env and connect to MySQL on `DB_HOST` and `DB_PORT`. Then:

```bash
export RUN_INTEGRATION=1
# Host/port/cache/broker can come from your shell/.env.
# Integration settings force DB_NAME=mda_integration and prefer root
# (DB_ROOT_PASSWORD or DB_USER=root) so pytest-django can CREATE DATABASE.
python3 -m pytest --override-ini="addopts=-ra" --ds=config.settings.integration apps tests/integration
```

With Compose MySQL on the published host port (example `3307`):

```bash
set -a && source .env && set +a
export RUN_INTEGRATION=1
export DB_HOST=127.0.0.1 DB_PORT="$MYSQL_HOST_PORT"
export CACHE_URL="redis://127.0.0.1:${REDIS_HOST_PORT}/15"
export CELERY_BROKER_URL="amqp://${RABBITMQ_USER}:${RABBITMQ_PASSWORD}@127.0.0.1:${RABBITMQ_HOST_PORT}//"
python -m pytest --override-ini="addopts=-ra" --ds=config.settings.integration apps tests/integration
```

That command runs the app feature tests and `tests/integration` on MySQL and Redis, and publishes Celery work to RabbitMQ. The worker fixture purges the queue, then consumes tasks for the broker checks.

The GitHub Actions `integration` job runs the same command with service containers.

Static checks:

```powershell
python -m ruff check .
python -m ruff format --check .
basedpyright
python manage.py check
```

## Security notes

- Secrets are read from environment variables; `.env` is git-ignored.
- The production settings require a non-development secret key and explicit
  allowed hosts.
- Health responses never include credentials, internal paths or exception
  details.
- Request bodies and authorization headers are not logged. Structured log
  fields with names containing password, secret, token, authorization, cookie
  or API key are redacted.
- The ingestion root is configured server-side; no API accepts arbitrary paths.
- The readiness endpoint is intentionally public so orchestrators can probe it;
  business APIs use DRF authentication and permission defaults.
