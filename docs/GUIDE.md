# Core AI & Data toolkit: guide

How to use the service, behind the [README](../README.md): a section per
feature, with worked examples. Every route, with its parameters, body and
answer, is in `/docs` (and `/openapi.json`); every setting with its default is
in [env.example](../env.example); how the code is organised is in
[STRUCTURE.md](../STRUCTURE.md).

- [Setup details](#setup-details)
- [Using the API](#using-the-api)
- [Configuration](#configuration)
- [Example usage](#example-usage)
- [Images and audio in chat](#images-and-audio-in-chat)
- [Tools and JSON replies](#tools-and-json-replies)
- [Completions, log probabilities and token counts](#completions-log-probabilities-and-token-counts)
- [Embeddings, reranking, transcription and model status](#embeddings-reranking-transcription-and-model-status)
- [Tables: workspaces of JSON rows](#tables-workspaces-of-json-rows)
- [Enrichers: look values up in outside services](#enrichers-look-values-up-in-outside-services)
- [Traces and evals: debug requests, benchmark models](#traces-and-evals-debug-requests-benchmark-models)
- [Model servers](#model-servers)
- [Model memory](#model-memory)
- [Performance tips](#performance-tips)
- [Troubleshooting](#troubleshooting)

## Setup details

### Container (Docker or Podman)

```bash
make up                              # build the image and start it; same as: docker compose up --build -d
make up COMPOSE="podman compose"     # Podman
make logs                            # follow the log for the setup link
make down                            # stop; model weights and data stay in named volumes
```

Model weights live in one named volume and everything else the service keeps
in another, `data` (its `DATA_DIR`: the wizard's settings, request history,
`/db` tables, the buckets' files, jobs and evidence captures with their
signing key), so they survive `down`/`up` and image rebuilds. The image's
torch is the CPU build, which saves about 3 GB. On an NVIDIA host (with the
NVIDIA Container Toolkit), `TORCH=cuda make up` builds the CUDA one and gives it
the GPUs: it adds `docker-compose.cuda.yml` (`docker compose -f
docker-compose.yml -f docker-compose.cuda.yml up --build -d`). Without compose,
`docker build --build-arg TORCH=cuda` and `docker run --gpus all`. If the CPU
build meets a GPU, startup warns. A third volume, `envs`, holds the job environments
(AutoGluon's, several GB) that the Set up button installs from `/admin`.

Without compose, mount the weights and the data so they persist:

```bash
docker build -t core-ai-data-toolkit .      # podman build -t core-ai-data-toolkit .
docker run -d -p 8000:8000 --name core-ai-data-toolkit \
  -v core-ai-data-toolkit-hf-cache:/app/.cache/huggingface \
  -v core-ai-data-toolkit-data:/app/data \
  core-ai-data-toolkit
```

`podman build` and `podman run` take the same arguments.

### Local

Needs [uv](https://docs.astral.sh/uv/) and, for the browser pages, Node 22.12+.

```bash
make install    # uv sync (Python deps from uv.lock into .venv) + build the pages into src/api/static
make run        # python main.py; then open the setup link it logs
make dev        # the same with auto-reload
make test       # unit tests, Python and frontend (no model downloads, no torch needed)
make lint       # ruff (unused imports and variables, undefined names), pyright on api/app.py and the Makefile's TYPED, and the frontend's tsc
```

On Linux, uv installs torch's CPU build. With an NVIDIA GPU, leave out the
`cpu` group for PyPI's CUDA build: `export UV_NO_GROUP=cpu` before `make
install`, and keep it set, since `uv run` syncs again.

Without make or uv: `pip install -r requirements.txt` (the pinned export of
`uv.lock`; `requirements.cuda.txt` for an NVIDIA GPU), `(cd frontend && npm ci
&& npm run build)`, `python main.py`.
The API works without the page build; the pages then explain how to build them.

Optional extras:

```bash
uv sync --extra vega --extra strands # the decision models for POST /v1/decisions: vegaml, Strands Decider
scripts/setup_job_env.sh autogluon   # the AutoGluon jobs' own environment (Python 3.13)
make lock                            # after editing pyproject.toml: refresh uv.lock and the requirements files
```

### Frontend

The pages are a React + TypeScript app in `frontend/`, built with Vite into
`src/api/static` (not committed). The UI is Tailwind CSS v4 with
[shadcn/ui](https://ui.shadcn.com) components (Radix primitives, copied into
`frontend/src/components/ui/`), lucide icons and `motion` for animations. The
theme (light, dark, or the system's) and the style (modern, terminal, metro)
are chosen in Settings, under Appearance, and kept per browser.

```bash
cd frontend
npm run dev        # http://localhost:5173/admin and /admin/setup with hot reload;
                   # API calls go to the server on :8000 (AI_TOOLKIT_URL to change it)
npm run typecheck  # tsc
npm test           # unit tests
npm run test:e2e   # build, then open every page, section and tab in a browser (npx playwright install chromium once)
npm run build      # typecheck, then build into src/api/static
npm run gen:api    # after an API change: refresh openapi.json and the generated types
```

Every API call in the pages is typed from the API's OpenAPI schema
(`frontend/src/shared/api-schema.d.ts`, generated from `frontend/openapi.json`):
the client takes a route's path as the schema writes it (`"/jobs/{id}"`) and
gets its parameters, body and reply types from there. The pytest suite fails
when that file is out of date, so an API change cannot silently break the pages.

Two versions of TypeScript are installed: 7 (`typescript-7` in `package.json`), which `npm run typecheck` runs, and 5,
which openapi-typescript (`npm run gen:api`) needs. Once it takes 7, `typescript` can be 7 and the second one goes.

Useful environment variables (see `env.example`): `DEFAULT_DEVICE` (auto/cpu/cuda/mps),
`MAX_MEMORY_GB` (see [Model memory](#model-memory)), `RELOAD` and
`DEBUG` (development only), `MAX_GENERATION_LENGTH`, and `IMAGE_DIR`, the only
directory a vision-language request's `image` is read from.

## Using the API

The dashboard calls the same routes a client does, and `/docs` lists them all,
each with the key it takes. These show how they go together.

### Run a model
```bash
POST /inference
Content-Type: application/json

{
  "model_id": "Qwen/Qwen2.5-0.5B-Instruct",
  "task": "text-generation",
  "input": {"text": "Hello, how are you?", "max_length": 100, "temperature": 0.7}
}
```

```json
{
  "task": "text-generation",
  "result": {"text": " I'm fine, thanks."},
  "model_used": "Qwen/Qwen2.5-0.5B-Instruct:text-generation",
  "processing_time": 0.41,
  "cold_start": false,
  "revision": "989aa7980e4cf806f80c7fef2b1adb7bc71aa306"
}
```

`revision` is the Hub commit of the weights that answered, read from the Hub
cache when the model loaded (null for a local folder or a model server's
model); `GET /models/status` shows it for each loaded model too.

Each task has a fixed contract: what `input` takes and what `result` holds,
whichever model serves it. A field the task does not take is rejected with 422.
`GET /tasks` returns every contract as JSON Schema, `/docs` shows each task's
request and response, and [STRUCTURE.md's table](../STRUCTURE.md#tasks) lists
the tasks with their built-in models.

`max_length` is the number of new tokens to generate; the prompt does not count.
Left out, the model's own default applies. Prompts longer than the model's
context window are trimmed from the start.

### Models in memory

A model loads on its first request, or ahead of it with the admin key:

```bash
curl -X POST localhost:8000/models/load -H "X-API-Key: $ADMIN_API_KEY" -H 'content-type: application/json' \
  -d '{"model_id": "AnkitAI/Sensible-ModernBERT-Sentiment-Analysis", "task": "text-classification", "pin": true}'
curl localhost:8000/models/status -H "X-API-Key: $ADMIN_API_KEY"   # loaded models, memory, each one's line
curl -X DELETE localhost:8000/models/AnkitAI/Sensible-ModernBERT-Sentiment-Analysis/text-classification \
  -H "X-API-Key: $ADMIN_API_KEY"
```

A pinned model is never evicted by the cache, the idle timeout or a lower
limit; only unloading it (or `DELETE /models/clear`) removes it, and
`PINNED_MODELS` pins at startup. `PUT /models/{model_id}/{task}/pin` with
`{"pinned": true}` or `false` pins or unpins a loaded one, as the **Pin**
button of `/admin#/running` does. Besides the loaded models and memory use,
`GET /models/status` gives `loads_pending` and, per model, `in_use`, `queued`
(requests waiting for a slot), `avg_request_ms` and `estimated_wait_ms` (what
the next request would wait), so a caller with the admin key can pick the model
with the shortest line.

`GET /models/catalog` lists each task's models with their description, tags,
status and whether they are on disk, as the Models section of `/admin` and the
*Browse* buttons of its playground show them. Describe your own models with a
`ModelCard` (see [models/README.md](../src/models/README.md)), or with
`description` and `tags` in `MODEL_SERVERS_FILE`.

A model's first load downloads its weights into the Hugging Face cache (under
`HF_HOME`, `~/.cache/huggingface` unless it is set), where they stay. A gated
or private repo needs a Hugging Face token: set `HF_TOKEN` in the environment
or the `.env` file, and the downloads of jobs and model servers use it too. To
free the disk, delete a model's weights, as **Delete weights** in a model's
details does; it is refused while the model is loaded, and the weights of a
trained model (its job's folder) or of a GGUF server (its file) are not the
cache's to delete:

```bash
curl -X DELETE "localhost:8000/models/weights?model_id=AnkitAI/Sensible-ModernBERT-Sentiment-Analysis&task=text-classification" \
  -H "X-API-Key: $ADMIN_API_KEY"
```

### Jobs

Jobs need the admin key. See [jobs/README.md](../src/jobs/README.md) to add a job. A
job whose environment is not installed yet is refused; the Set up button in
`/admin` installs it, locally and in a container alike, by queueing
`{"job": "setup-env", "params": {"name": "autogluon"}}`.

#### AutoGluon: from a table to a served predictor

In `/admin`, the ML section (under Models) does it in a few clicks:

1. The first time, **Set up** installs AutoGluon's environment (about 1.8 GB,
   a few minutes; its log shows as it goes). On Linux its torch is the CPU
   build unless `JOB_DEVICE` lets jobs use a GPU (`auto` or `cuda`): then it is
   the CUDA one. Fast, Good and Best run well on a CPU; the job's
   `extreme_quality` preset (`POST /jobs`) wants a GPU.
2. **New predictor**: choose *Predict a column* or *Forecast a series*, and
   drop in a CSV (any delimiter), TSV, JSON Lines, JSON or Parquet file. Its summary
   shows each column's type, missing share and distinct values.
3. Pick the column to predict. Columns with a value per row (IDs) start ticked
   to be ignored. For a series, pick the timestamp, the value, the series ID
   column if the file holds several, and how many steps ahead.
4. Give it a name, a time limit and a quality (Fast, Good or Best), then
   **Train**. Its page shows the progress, then how good it is: the score on
   a fifth of the rows held back from training (an error such as RMSE shown
   positive, "lower is better"), the models it tried, which columns matter,
   and, for classification, each class's precision and recall; for a series,
   its forecast.
5. Try one row on its page, or predict a whole file (a job, to download as
   CSV). Its model ID, `autogluon:<job id>`, works in eval runs, workflows and
   `POST /inference`, and it is listed in `/models/list`.

The same through the API:

```bash
KEY=your-admin-key
# Install the environment once; then upload the table
curl -X POST localhost:8000/jobs -H "X-API-Key: $KEY" -H 'content-type: application/json' \
  -d '{"job": "setup-env", "params": {"name": "autogluon"}}'
curl -X POST 'localhost:8000/jobs/data?name=churn.csv' -H "X-API-Key: $KEY" --data-binary @churn.csv
curl localhost:8000/jobs/data/churn.csv/summary -H "X-API-Key: $KEY"   # rows, columns, first rows

# Train: 20% of the rows are held back to score on (test_share)
curl -X POST localhost:8000/jobs -H "X-API-Key: $KEY" -H 'content-type: application/json' -d '{
  "job": "autogluon-tabular",
  "params": {"train_file": "churn.csv", "label": "churn", "name": "Churn", "time_limit": 300,
             "presets": "medium_quality", "ignored_columns": ["customer_id"]}}'
# -> 202 {"id": "349f1ef7417244b2", "status": "queued", ...}

# Its result once it succeeded: the model ID, the scores, the leaderboard
curl localhost:8000/jobs/349f1ef7417244b2 -H "X-API-Key: $KEY"
# -> {"status": "succeeded", "result": {"model_id": "autogluon:349f1ef7417244b2", "task": "tabular-prediction",
#     "eval_metric": "accuracy", "test_score": 0.975, "test_rows": 80, "lower_is_better": false, ...}}
curl localhost:8000/jobs/349f1ef7417244b2/files/report.json -H "X-API-Key: $KEY"   # importance, report

# Predict rows (a client key works too), or a whole file as a job
curl -X POST localhost:8000/inference -H "X-API-Key: $KEY" -H 'content-type: application/json' -d '{
  "model_id": "autogluon:349f1ef7417244b2", "task": "tabular-prediction",
  "input": {"rows": [{"age": 70, "income": 41.2, "city": "oslo"}], "probabilities": true}}'
# -> {"result": {"predictions": ["no"], "probabilities": [{"no": 0.99, "yes": 0.01}]}, ...}
curl -X POST localhost:8000/jobs -H "X-API-Key: $KEY" -H 'content-type: application/json' -d '{
  "job": "autogluon-predict", "priority": "high",
  "params": {"predictor": "349f1ef7417244b2", "data_file": "new_customers.csv"}}'
# -> its result names predictions.csv: GET /jobs/<that id>/files/predictions.csv
```

A forecaster is trained the same way with `autogluon-timeseries`
(`"train_file": "sales.csv", "timestamp_column": "day", "target": "sold",
"prediction_length": 7`, and `"id_column"` when the file holds several
series). Its job writes the next steps of every series to `forecast.csv`; the
score is a validation score, on the last steps of each series, which the
models were not fitted on. Every quality downloads small pretrained models
(Chronos-2, Toto-2) from the Hugging Face Hub on its first training.

**Queued work and priority.** Jobs, eval runs and judging wait in one queue
(`src/tasks/runner.py`), each kind with a limit of its own: `MAX_RUNNING_JOBS`
jobs at once, one eval run, two judges, so a long training job never holds up
a run. `POST /jobs`, `POST /jobs/schedules`, `POST /admin/runs` and
`POST /admin/runs/{id}/judge` take a `"priority"` of `"high"`, `"normal"` (the
default) or `"low"`. Each kind starts
the most urgent task first, then one whose model is loaded already, then the
oldest: the runs for the models in memory finish before another model has to
be loaded. An eval run's requests carry its priority, so live requests (high
unless they send `X-Priority`) go first when models compete for memory. Work
queued when the service stops is still queued when it starts again. An eval
run or a judging the service stopped under goes back in the queue and goes on
where it stopped (it skips the examples it answered, the items it judged); after
a crash it is resumed at most twice, so a run that brings the service down
cannot do it at every start. A job that was running is marked failed
(interrupted): it would start over from scratch. Its retries are
not used for it, and its webhook (`job.finished`) is sent as it is marked.

**Retries and timeouts.** `POST /jobs` and `POST /jobs/schedules` (for the jobs
the schedule submits) also take:

```bash
POST /jobs  {"job": "fetch-prices", "params": {...}, "retries": 3, "retry_delay_s": 30, "timeout_s": 600}
```

A job that runs past `timeout_s` seconds is stopped, its whole process group
with it, and fails with a "Timed out" error. A job that fails, by a timeout or
otherwise, goes back in the queue until it has been retried `retries` times
(0 to 10; none by default). It waits `retry_delay_s` (default 30) before the
first retry, then twice as long before each next one, up to an hour. While it
waits it is `queued` with its last `error`, `retried` counts the retries so
far, and `not_before` says when the next one starts. The same log goes on, with
a `--- retry 1 of 3 ---` line where each retry starts. Neither a cancel nor
the service stopping under a job is retried, a wait survives a restart, and
webhooks hear only the last outcome.

#### Schedules and webhooks
```bash
POST /jobs/schedules   {"name": "nightly", "job": "autogluon-tabular", "params": {...}, "cron": "0 3 * * *"}
POST /jobs/schedules   {"job": "word-count", "params": {...}, "interval_s": 3600, "webhook_url": "https://example.com/hook"}
```

A schedule runs a job on a five-field cron expression (`minute hour
day-of-month month day-of-week`, server local time; `*/15`, `1-5`, `1,15`
work as in cron) or every `interval_s` seconds (at least 60). The scheduler
checks every 15 seconds, and never overlaps a schedule with itself: a run that
comes due while the previous job is still going is skipped. A run missed while
the service was down is made once when it is back, not once per miss; a cron
run more than an hour late is skipped until its next time, so a nightly job
does not start at noon after a long downtime. A schedule keeps the last
`keep_last` jobs it made that ended (100 unless it says; `null` keeps every
one): when one ends, the older ones are deleted with their folders, but a job
that trained a model, which is served from its folder.
A schedule is changed with `PUT` (its next run is recomputed when its cadence
changed or it was switched on or off; `"enabled": false` pauses it) and run at once with `POST /jobs/schedules/{id}/run`. The dashboard's
**Jobs** section (`/admin#/jobs`) edits schedules, submits jobs, follows their
progress and logs, and tests webhooks (`POST /queue/webhooks/test` sends a test
event to a receiver and reports its answer).

Webhooks: every finished job (`job.finished`), eval run (`run.finished`),
workflow run (`workflow.finished`), backup (`backup.finished`), import
(`import.finished`), bucket copy (`copy.finished`) and vector fill
(`vectors.finished`), every alert firing or resolving (`alert.fired`,
`alert.resolved`, below), and every row through a workflow's Notify node
(`workflow.row`, under Workflows), is POSTed as `{"event", "time", "data"}` to
the URLs in `WEBHOOK_URLS`, to the endpoints saved in `/admin` that name it,
and to the `webhook_url` the job, schedule or run
names itself (`POST /jobs`, `POST /jobs/schedules`, `POST /admin/runs` and
`POST /workflows/{id}/run` take one; it must be a public address, as a saved
endpoint's must, unless `WEBHOOK_ALLOW_PRIVATE`). `X-Toolkit-Event`
names the event.

An endpoint hears only the events it names (every one when it names none),
and may sign with a secret of its own. Its URL must be a public address unless
`WEBHOOK_ALLOW_PRIVATE` is on, since the admin key must not reach the host's
network:

```bash
# Backups and alerts to the on-call channel, signed with its own secret
PUT  /queue/webhooks/endpoints/on-call  {"name": "on-call", "url": "https://hooks.example.com/oncall",
                                         "events": ["backup.finished", "alert.fired", "alert.resolved"],
                                         "secret": "ONCALL_WEBHOOK_SECRET"}
PUT  /queue/webhooks/endpoints/on-call/secret  {"value": "..."}   # kept encrypted; deliveries wait until it is set
POST /queue/webhooks/test               {"endpoint": "on-call"}   # signed as its deliveries are
```

A receiver that wants its own shape (Slack, Discord, ntfy) gets an endpoint
with a `body` template: JSON whose strings name `{event}`, `{time}`, `{data}`
or a field of the data, filled from each event. A string that is only one
placeholder takes the value as it is (a number stays a number); in other text,
an object is written as its JSON and a missing field as nothing. A placeholder
that names anything else is refused when the endpoint is saved:

```bash
# Alerts straight into a Slack channel (an incoming webhook's URL)
PUT  /queue/webhooks/endpoints/slack  {"name": "slack", "url": "https://hooks.slack.com/services/T000/B000/XXXX",
                                       "events": ["alert.fired", "alert.resolved"],
                                       "body": {"text": "{event}: {data.name} is {data.value} {data.unit} ({data.label})"}}
# -> Slack gets {"text": "alert.fired: disk-space is 8.2 GB (Free disk)"}
```

Alerts are rules over the service's own figures, checked every minute or so
(the **Alerts** section, `/admin#/alerts`). A rule that starts to hold sends
`alert.fired`, and `alert.resolved` when it stops or when it is disabled or
deleted while firing; its state is kept, so a restart fires nothing again.
With `for_s` it is `pending` until it has held that long, so a value about
the threshold does not flap. `no_data` and `unreadable` say what a check
with no value does: count as ok (no data's default), keep the state (an
unreadable measure's), or fire. Both events name the `incident`, so a
receiver matches a `resolved` to its `fired` even when it arrives first.
With `repeat_s`, a rule still firing sends `alert.fired` again that often
(`"repeat": true`). Each rule keeps its last 50 changes told (`history`),
which its page in the Alerts section lists:

```bash
# No backup has succeeded for a day (or ever)
PUT  /admin/alerts/backup-age  {"name": "backup-age", "measure": "hours_since_ok", "kind": "backup", "op": ">", "threshold": 25}
# More than 5 % of one model's requests failed over the last 10 minutes
# for 5 minutes, judged on 20 requests or more; traffic stopping keeps it firing
PUT  /admin/alerts/ner-errors  {"name": "ner-errors", "measure": "error_rate", "model_id": "dslim/distilbert-NER",
                                "op": ">", "threshold": 5, "window_s": 600, "for_s": 300,
                                "min_requests": 20, "no_data": "keep"}
# What it reads now, changing nothing
POST /admin/alerts/check       {"name": "x", "measure": "disk_free_gb", "op": "<", "threshold": 10}
# -> {"value": 182.4, "holds": false, "error": null}
GET  /admin/alerts             # the rules with their state, value and last check, and the measures they may watch
```

Each message carries the [Standard Webhooks](https://www.standardwebhooks.com)
headers: `webhook-id` (the same across its retries, so a receiver can drop a
duplicate), `webhook-timestamp` (when that attempt was sent, so each retry is
signed again) and, with `WEBHOOK_SECRET` set, `webhook-signature`
(`v1,<base64 HMAC-SHA256 of "id.timestamp.body">`), which any Standard
Webhooks library verifies given the secret as
`whsec_<base64 of WEBHOOK_SECRET>`.

Only a 2xx answer counts as delivered. Each delivery waits in the task queue,
so a restart does not lose it: one not sent yet goes out at the next start,
and one the service stopped under is sent again, with the same `webhook-id`.
A delivery that gets no answer, or any other status, is tried again after 30
seconds, then after twice as long each time up to an hour: ten retries over
about four hours. A receiver that answers `410 Gone` is not asked again. A
URL that does not answer in time is sent one delivery at a time until it
answers, its others waiting for their retry, so it never holds up the
deliveries to other URLs. A delivery that fails for good leaves a warning in
the log.

### The queue: background work of every kind

Jobs, eval runs and their judging, webhook deliveries, bucket copies, imports, vector fills, backups and workflow runs are all tasks on
one queue, each kind with its own limit. `GET /queue` (admin) lists them in one shape, newest first, and the Running
section of `/admin` shows the newest:

```
GET  /queue?kind=webhook&status=failed&limit=20     # {tasks: [...], next}: pass next as cursor for the page after
GET  /queue?status=queued&status=running            # the work not done yet
POST /queue/{id}/cancel                             # cancel a queued task, or stop a running one
```

Each task says its `kind`, what it works on (`ref`: a run's id, a bucket, a workflow), its `status` (queued, running,
succeeded, failed, cancelled), `progress` and `message`, and its retries. A page goes on where the last one stopped,
however many tasks came since. A kind's own routes say more (a job's log, a run's scores); an eval run's own cancel
stops its judging too. A webhook delivery under way is let finish, and a cancelled copy is asked for again at the
bucket's next upload or the hourly check while its files wait.

What runs by itself is listed in one place too: `GET /queue/schedules` answers every schedule of every kind (a job's,
an eval run's, a workflow's trigger, the backup's), each with its `kind`, cadence, next run and its last task's status,
and the Running section shows them, the soonest first. Each is changed where it was made, which its row links to.

### Client keys: one per machine
`ADMIN_API_KEY` is the superadmin key: it opens every route, and nothing in
`/admin` can revoke it. Each server or machine that calls the service gets a
client key of its own. A client key opens the client routes (inference,
`/v1`, `/db` rows, evidence…) and never the admin's. You can give it an
expiry and revoke it on its own.

```bash
# Make one (admin key): the reply is the only time the token is shown
curl -X POST localhost:8000/admin/keys -H "X-API-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" -d '{"name": "worker-3", "expires_in_days": 90}'
# -> 201 {"id": "3f2a9c1e", "name": "worker-3", "state": "live", "created_at": 1793750400.0,
#         "expires_at": 1801526400.0, "revoked_at": null, "last_used_at": null,
#         "token": "aitk_3f2a9c1e_Qm9vbGVhbi..."}

# The machine sends it as a Bearer token or X-API-Key
curl localhost:8000/v1/models -H "Authorization: Bearer aitk_3f2a9c1e_Qm9vbGVhbi..."

# The keys, newest first, with when each was last used; never a token
curl "localhost:8000/admin/keys?state=live" -H "X-API-Key: $ADMIN_API_KEY"

# Rotate: make worker-3's next key, move the machine to it, then revoke the old one
curl -X POST localhost:8000/admin/keys/3f2a9c1e/revoke -H "X-API-Key: $ADMIN_API_KEY"
# From its next request on: 401 {"detail": "API key revoked"} ("API key expired" past its expiry)
```

Once the first client key is made, the client routes need a key, even without
`API_KEY`. Revoking every client key does not open them again. So once the
machines have client keys, you can delete `API_KEY` from `.env`, and the only
key left in plain text is the superadmin's. The service keeps only each key's
SHA-256. It reads all of them into memory at startup, so checking a request
never touches the database, and a revoke holds from the very next request.
The audit log names the client key an entry carried (`key_id`). The **API keys** tab of the dashboard's
Settings (`/admin#/keys`) does the same as these calls. Making a key is refused (409)
while `ADMIN_API_KEY` is not set.

#### What a key may reach: grants
A key made without grants reaches every table and model a client key does. Its `grants` narrow that: `tables`
maps `workspace.table`, `workspace.*` or `*.*` to the actions it may take there (`read`, `write`, `delete`, and
`act`, to run a table's actions, or `act:<name>` to run only that one), `models` lists the only models it may run, and `manage_models` lets it load,
unload and pin those models. A field left out (null) leaves that alone.

```bash
# An indexer: reads and writes the docs workspace, deletes only in docs.chunks,
# reads the default workspace's evidence, runs one embedding model
curl -X POST localhost:8000/admin/keys -H "X-API-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" -d '{
  "name": "indexer",
  "grants": {
    "tables": {"docs.*": ["read", "write"], "docs.chunks": ["delete"], "default._evidence": ["read"]},
    "models": ["BAAI/bge-small-en-v1.5"]
  }}'

# Change them later, under the same token: from the key's next request on
curl -X PATCH localhost:8000/admin/keys/3f2a9c1e -H "X-API-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" \
  -d '{"grants": {"tables": {"docs.*": ["read"]}, "manage_models": true}}'

# What it may not do: 403 {"detail": "This key may not delete docs.notes"}
curl -X DELETE localhost:8000/db/docs/notes/n1 -H "Authorization: Bearer aitk_3f2a9c1e_..."
```

Entries add up: a key may do what any entry naming the table (`docs.chunks`), its workspace (`docs.*`) or every
workspace (`*.*`) allows, and a table no entry names is shut. A request on one table (its rows, a bucket's files)
needs the action there. One that reaches past one table needs it on the workspace's own entry (`docs.*` or `*.*`):
listing the workspace's tables, a transaction, edges and the graph, a row's walks, `_expand`. Listing every
workspace (`GET /db`) needs `*.*`. A workspace's evidence is `workspace._evidence`. Its views are
`workspace._views`: `read` there runs every view of the workspace and `view:<name>` only that one
(`{"docs._views": ["view:top_tags"]}`), without the tables they read, since a view is the admin's choice of what a
client may see (`read` on `docs.*` runs them too). `PATCH` on a row answers the
whole row, so it takes `read` as well as `write`. A delete that cascades follows the table's schema, which the admin
chose. The service's own workspaces still need the admin key.

`models` holds every model the key's own requests run, the embedding of a table's vector field among them: a key
whose list leaves out a table's embedding model gets 403 writing rows there or searching it by text. A workflow the
key invokes runs the models the admin chose for it.

#### How much each key may send: limits
A key's `grants` can also hold `limits`: `requests_per_minute`, `inputs_per_minute` (what its requests have models
work through: an embedding's texts, a reranker's documents and a batch's inputs each) and `in_flight` (its requests
under way at once). The first two hold a minute's worth at once and refill as the minute goes. Inputs are taken once a
request was answered, so one request may go over, and the key's next ones wait until the minute's worth has made them
up. Past a limit, the key's requests get `429` with `Retry-After` in seconds, before their body is read; the OpenAI
SDKs wait and retry on it by themselves. The admin's key and `API_KEY` are never limited. The counts are held in
memory: changing a key's limits starts it afresh, and so does a restart for every key.

```bash
# The indexer above (its id 7c41d0b2): at most 600 requests and 20,000 texts to embed a minute, 8 at once. PATCH
# replaces the key's whole grants, so its tables and models go with the limits (left out, they would open every
# table and model).
curl -X PATCH localhost:8000/admin/keys/7c41d0b2 -H "X-API-Key: $ADMIN_API_KEY" -H "Content-Type: application/json" -d '{
  "grants": {
    "tables": {"docs.*": ["read", "write"], "docs.chunks": ["delete"], "default._evidence": ["read"]},
    "models": ["BAAI/bge-small-en-v1.5"],
    "limits": {"requests_per_minute": 600, "inputs_per_minute": 20000, "in_flight": 8}
  }}'
# Past one: 429 {"detail": "This key is over its limits: try again in 3 s"}, with Retry-After: 3
```

#### How much each key sends: usage
Every request a client sends is counted under the key it carried, by route and hour: how many were answered,
refused (4xx), throttled (429) or failed (5xx), and their time. An expired or revoked key counts under its own id,
`api_key` counts the requests with `API_KEY`, `unknown` those with a key that opens nothing, and `none` those refused
for having no key (a 401); the admin's are not
counted (nor `API_KEY`'s while `ADMIN_API_KEY` is unset, as it is the admin's key then). The counts are written each minute and kept `KEY_USAGE_RETENTION_DAYS` (default 90). The **Usage** card of
the API keys tab shows them.

```bash
# Each key's requests by route over the last 24 hours (since: any Unix time; key_id: one key's)
curl "localhost:8000/admin/keys/usage?key_id=3f2a9c1e" -H "X-API-Key: $ADMIN_API_KEY"
# -> {"usage": [{"key_id": "3f2a9c1e", "name": "worker-3", "route": "POST /v1/embeddings", "ok": 1840,
#                "refused": 2, "throttled": 0, "failed": 0, "duration_ms": 51230.5}, ...], "retention_days": 90.0}
```

### Audit log
```bash
GET /admin/audit                                         # the newest 100 changes, newest first
GET /admin/audit?method=DELETE&outcome=refused&actor=client&route=/db&since=<unix time>&cursor=<the last page's next>
GET /admin/audit?key_id=3f2a9c1e                         # what one client key changed or deleted
```

Every change made through a route that needs the admin key or through the
setup wizard (`POST`, `PUT`, `PATCH`, `DELETE`), and every delete whatever
key it takes (a `DELETE`, a `POST` to `_bulk-delete` or `_edges/_delete`, and
a `_transaction`, which may delete), goes in the audit log, refused attempts too: a client key's
`DELETE` it has no grant for is there with its `403`. One without a key, or with a key that opens
nothing, changed nothing and is not kept: the key usage counts it by the hour (`none`, `unknown`),
so strangers cannot fill the log. An entry holds the method, the route
(`/db/{workspace}/{table}`) and the path asked for with its query, the
status, how long it took, the key it carried (`actor`: `admin`, `client`,
or `open` while no key is set; `key_id` names a client key, live or not), the client's address,
`X-Forwarded-For` and the User-Agent. Request bodies are never kept, so no
key an admin saves lands in it. The admin POSTs that only read or try
something are left out, such as `/db/{ws}/_query`, a view's try, a
workflow's dry run, the model server probe, an enricher's, a remote's and the
webhook test, and an alert's check (each marked `@audit.reads` where it is
declared, `src/api/audit.py`), and so is the save an open desk makes by itself
(`@audit.autosaves`); making and deleting a desk are kept. Entries are
kept `AUDIT_RETENTION_DAYS` (default 365; 0 keeps none) in the
database. The **Audit log** tab of the dashboard's Settings (`/admin#/audit`) lists them
with the same filters. It needs the admin key.

### Metrics
```bash
GET /metrics            # Prometheus text format; the client or admin key as the scrape's bearer token
```

Counters since the process started (`ai_toolkit_requests_total` by model, task
and status, `ai_toolkit_cold_starts_total`, `ai_toolkit_tokens_total` by
prompt and completion, `ai_toolkit_model_events_total`), a latency histogram
per task (`ai_toolkit_request_duration_seconds`), and gauges read when
scraped: loaded models and their budgeted memory, requests in flight and
queued, the budget and the device's free memory, process and host memory,
GPU memory, the background tasks queued and running by kind
(`ai_toolkit_tasks`), and the data folder's free disk
(`ai_toolkit_data_disk_bytes`). The dashboard's own history stays in the database.

### Evidence capture

A browser extension stores each page it captures with `POST /evidence/captures`
(its body is below): a signed record in a hash chain, with the page's files. The
routes under `/evidence` list a workspace's cases and captures, annotate and
search them, keep each case's to-do list, and verify the chain.

Evidence is kept by workspace, the unit that is isolated, verified and exported, and its workspaces are the
[`/db` workspaces](#tables-workspaces-of-json-rows): each holds its own cases, its own hash chain and its own files,
in five tables of its own (`evidence_cases`, `evidence_captures`, `evidence_annotations`, `evidence_todos`,
`evidence_search`). Those are kept tables: `/db` shows them with the admin key, read-only, and a workspace that holds
them cannot be dropped. They are made on the workspace's first capture, case or to-do list; until then the
workspace reads as an empty ledger with only the inbox, so looking at a workspace from the Evidence section leaves it
as it was. Since that first write makes a workspace one that cannot be dropped, in any workspace but the default one
it takes the admin key: a client key (an application's) writes evidence only in the default workspace and in
workspaces that hold their ledger already (`403` elsewhere). The routes about cases, captures and verifying take
`?workspace=`, the workspace's name; without it they act in the default workspace (so the browser extension, which
names none, captures there). Make a workspace as any other, with a label saying what it holds, open it to evidence
with a first case made with the admin key (as the Evidence section's are), and capture into it:

```bash
curl -X POST localhost:8000/db -H 'Content-Type: application/json' -d '{"name": "fraud_ring", "label": "Fraud ring"}'
curl -X POST 'localhost:8000/evidence/cases?workspace=fraud_ring' -H 'Content-Type: application/json' -d '{"name": "Case 42"}'
curl -X POST 'localhost:8000/evidence/captures?workspace=fraud_ring' -F metadata=@metadata.json -F file=@screenshot.png
curl 'localhost:8000/evidence/verify?workspace=fraud_ring'    # {"workspace": "fraud_ring", "ok": true, ...}
```

Each record names its workspace by that name, which is also the folder of its files: `DATA_DIR/evidence` for the
default workspace, `DATA_DIR/evidence/workspaces/fraud_ring/` for `fraud_ring`.

Annotations are tags and analyst notes added to a capture after it was taken. They are mutable and kept apart from the signed records, in the workspace's `evidence_annotations` table: nothing about them enters the record, its hash, the chain or `/evidence/verify`. `PUT` replaces the lists it names; tags are trimmed, their inner whitespace collapsed and repeats dropped case-insensitively (at most 64, 1–64 characters each); notes keep their `id` and `createdAt` when the body names a known id, get `updatedAt` when their text changed, and are new otherwise (at most 200, each up to 20000 characters). The reply, and each item of the `GET`, is `{captureId, tags, notes: [{id, text, createdAt, updatedAt}], updatedAt}`.

Search finds a workspace's captures across its cases, the way an investigator looks for every page they saw something on. `GET /evidence/search` takes `q`, words the captures must hold in their pages' text (the visible text of their HTML and MHTML snapshots and plain text files, read when they were captured), address, title, tags or notes. As in the tables' full-text search, every word must be there, a `"quoted phrase"` as written, `-word` must not, `word*` finds words starting so, and a domain such as `site.example.com` is one word. It also takes `case` (one case only), `tag` (as written), `since` and `until` (UTC times as ISO 8601 prefixes: `until=2026-10` takes all of October), `sort` (`relevance`, the default with `q`, `newest`, the default without, or `oldest`), `limit` (up to 200, default 50) and `cursor` (the previous page's `next`). Without `q` it lists the captures newest first: the workspace's timeline. Each result is a capture summary with its `caseId`, its `tags` and, for a search, a `snippet` of the text around the first word found. The words live in the workspace's `evidence_search` table, a row per capture written with it and again whenever its annotations change, derived and never part of a record. The dashboard's Evidence section has the search box above the cases.

Todos are a case's to-do list, kept the same way in the workspace's `evidence_todos` table, one row per case. `PUT` replaces the list, in the order given; a todo keeps its `id` and `createdAt` when the body names a known id, gets `updatedAt` when its text changed and `doneAt` when it was checked (cleared when unchecked), and is new otherwise (at most 500, each up to 2000 characters; `done` is false when left out). The reply, and the `GET`, is `{caseId, todos: [{id, text, done, createdAt, updatedAt, doneAt}], updatedAt}`, with `updatedAt` null for a case whose list was never saved.
The Evidence section shows each capture's tags and notes and the case's to-dos; the browser extension edits them.

To hand a case to someone who checks it without this service, export it (the case's **Export** button):

```bash
curl -o case-42.zip 'localhost:8000/evidence/cases/'$CASE'/export?workspace=fraud_ring'
```

The ZIP holds each capture's folder as it is kept (`record.json`, the exact bytes hashed and signed; `record.sig`;
`record.tsr` once a time stamp was granted; `artifacts/`), the signing key's `public-key.pem`, `case.json` (the
captures in the ledger's order with their hashes, the tags, notes and to-dos) and a `README.txt` with the `sha256sum`
and `openssl` commands that check them. A record's `prevRecordHash` may name a record of another case:
`/evidence/verify` checks the workspace's whole chain.

The `metadata` field is the extension's JSON: `caseId`, `artifacts` (each `{name, sha256, size?, mediaType?}`, hashed in the browser before upload) and whatever else it recorded (`page`, `network`, a note); one `file` field per artifact, named after it. The server re-hashes every file and refuses a mismatch, then builds the record (`evidence-capture/record/v3`; `v2` before workspaces): its `workspaceId`, the verified artifacts, the client metadata verbatim, the enrichers' findings about the page's server address and hosts, the receive time and the previous record's hash in the workspace's chain. Its RFC 8785 canonical bytes are hashed, Ed25519-signed and kept verbatim, in the database and as `DATA_DIR/evidence/captures/<id>/record.json` (`DATA_DIR/evidence/workspaces/<workspace>/captures/<id>/` in another workspace), with `record.sig`, `record.tsr` and the read-only `artifacts/`. Refusals come back as `{"detail": "...", "error": "..."}` (the `error` key is this API's; a body that does not validate is FastAPI's 422 `{"detail": [...]}`). A request with an `Origin` header must come from a browser extension (or one of `EVIDENCE_ALLOWED_ORIGINS`), so web pages cannot use these routes even with the key.

## Configuration

Settings are environment variables, read from the `.env` file too (a non-empty environment variable wins).
[`env.example`](../env.example) lists every one with its default and what it does; copy it to `.env`, or let the setup
wizard at `/admin/setup` write the keys. `GET /admin/config` (admin key) shows the values in effect, with keys reduced to
whether they are set, and the dashboard's Settings section shows the same with the warnings.

Most settings can be changed from `/admin` too (Settings, Service settings), which saves them to the `.env` file. A few
take effect at once (`ALLOWED_MODELS`, `MAX_MEMORY_GB`, `JUDGE_MODEL`, the evidence ones but `EVIDENCE_TSA_URL`); the rest when the service
restarts, and the card offers the restart once one waits for it. The keys, the folders, the address and port, and the
guards that keep the admin key from running code on the host or reaching its network (`MODEL_SERVERS_ALLOW_COMMANDS`,
`WORKFLOW_SCRIPTS`, `TRUST_REMOTE_CODE*`, `ENRICH_ALLOW_PRIVATE`, `WEBHOOK_ALLOW_PRIVATE`, `WEBHOOK_URLS`, `DEBUG`) are set on the host only, and so is any setting a real environment
variable gives, since it wins over the file:

```bash
curl -X PUT http://localhost:8000/admin/config -H "Authorization: Bearer $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"values": {"ALLOWED_MODELS": ["BAAI/bge-small-en-v1.5"], "MAX_INPUT_CHARS": 50000}}'
# {"applied": ["ALLOWED_MODELS"], "on_restart": ["MAX_INPUT_CHARS"], "evicted": [], "env_file": "..."}
curl -X POST http://localhost:8000/admin/restart -H "Authorization: Bearer $ADMIN_API_KEY"
```

The restart stops the service as Ctrl-C does (running tasks resume after it, models unload, the database closes) and
starts it again in the same process. It works when the service was started by `python main.py` (as `make up`'s
container is) without `RELOAD`; otherwise restart it the way it was started.

### Backups

Everything the service keeps is in one folder, `DATA_DIR` (`data/` by default, the `data` volume in the containers):
the database `toolkit.duckdb`, the buckets' files, the jobs' folders and inputs, what `/admin` saves (enrichers,
model servers, the API keys typed into it, encrypted) and the evidence captures with their signing key. A backup is
one archive of all of it, taken while the service runs: the database is copied as one transaction sees it, so writes
go on meanwhile and the copy holds none of them half-done. Take one from Settings > Backups in `/admin`, or:

```bash
curl -X POST localhost:8000/admin/backups -H "Authorization: Bearer $ADMIN_KEY"     # a task of kind "backup"
curl localhost:8000/admin/backups -H "Authorization: Bearer $ADMIN_KEY"             # the list, the schedule, the last task
curl -O localhost:8000/admin/backups/backup-20261121-030000.tar.zst -H "Authorization: Bearer $ADMIN_KEY"
curl -X PUT localhost:8000/admin/backups/schedule -H "Authorization: Bearer $ADMIN_KEY" \
  -H "Content-Type: application/json" -d '{"cron": "0 3 * * *"}'                 # daily at 03:00; {} stops it
```

Backups go to `BACKUP_DIR` (`DATA_DIR/backups` by default, which no backup holds), and only the newest `BACKUP_KEEP`
(7) are kept. An archive is a tar compressed with zstd, read back whole and checked before it is listed. A finished
backup is a `backup.finished` webhook event, so a failed one can alert you, and its result carries the archive's
SHA-256: a copy of it kept off the machine, to hold against the one a restore prints. The database is copied before
the files, so a bucket's file deleted in between can be missing beside its row. The copy is made in
`DATA_DIR/.snapshot` while it is packed, so the data's disk needs room for a second database for that while.

That folder is on the same disk as the data: copy the archives somewhere else (rclone, rsync, a synced or mounted
folder, another machine) for a backup that outlives the disk. A plain archive holds the evidence's signing key and
the API keys typed into `/admin` (encrypted with the master key), so keep it as safe as the service. Or seal them:

#### Sealed backups

With `BACKUP_RECIPIENTS` set, each archive is sealed with [age](https://age-encryption.org) to public keys you hold,
and named `.tar.zst.age`. The service can seal, never open: copied to a place you trust less, an archive gives
nothing away. It does not prove who made it, though (anyone with the public key can seal one): before restoring a
copy fetched from such a place, compare its SHA-256, which `restore --check` prints, with the one the
`backup.finished` webhook carried. Make the key pair on another machine, with `age-keygen` (or `rage-keygen`):

```bash
age-keygen -o key.txt            # Public key: age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p
```

Keep `key.txt`, the identity line (`AGE-SECRET-KEY-1...`), away from the service's machine: in a password manager,
or on paper. Put only the public key in the setting, in the `.env` file or the environment, and restart the service.
`/admin` shows it but cannot change it: a sealed archive holds the saved API keys, so whoever names a recipient can
read them, and the admin key must not. Two recipients (two people, or a second key in a safe) cover the loss of one:

```bash
BACKUP_RECIPIENTS=age1ql3z7hjy54pw3hyww5ayyfg7zqgvc7w3j2elw8zmrj2kg5sfn9aqmcac8p,age1...
```

A sealed archive also holds the saved API keys, opened, which a restore saves again under its own machine's master
key, so they come back on a new machine too. Give that machine its master key first (`SECRETS_MASTER_KEY`, or a
credential store); a restore without one says so, and once it is set, running the restore again brings the keys
back. Every restore of a sealed archive needs the identity, a rollback on the
same machine too, and an identity lost is every sealed backup lost. So check one now and then, while the service
runs: it reads the archive whole, changes nothing, and prints its SHA-256.

```bash
uv run main.py restore --check backup-20261121-030000.tar.zst.age --identity key.txt
# In the container, as it runs; the identity comes on stdin:
docker compose exec -T core-ai-data-toolkit python main.py restore --check backup-20261121-030000.tar.zst.age \
  --identity - < key.txt
```

Archives taken before the recipients were set stay plain, and go by `BACKUP_KEEP` as any other. So do the bare
`.tar` archives of earlier versions, listed as old: this version does not restore them, so restore one with
the version that made it, or delete them.

#### Restoring

Three things are not in a backup: the settings file (`.env`, or `ENV_FILE`, which holds keys in plain text; in the
image it is `DATA_DIR/settings.env`, left out all the same and left as it is by a restore), `model_servers.toml`
(`MODEL_SERVERS_FILE`), and the master key that opens the saved API keys (`SECRETS_MASTER_KEY`, or the operating
system's credential store on a desktop). Keep them apart: restored from a plain archive without the same master key,
the saved API keys cannot be opened and must be typed in again. `BACKUP_RECIPIENTS` is a setting, so a restore leaves
it as it is; one that finds it naming other recipients than the archive was sealed to says so.

To restore, stop the service, then:

```bash
make restore FILE=data/backups/backup-20261121-030000.tar.zst          # or: uv run main.py restore <archive>
make restore FILE=data/backups/backup-20261121-030000.tar.zst.age IDENTITY=key.txt
# In the container, with the service stopped (make down); the identity comes on stdin:
docker compose run --rm -T core-ai-data-toolkit python main.py restore backup-20261121-030000.tar.zst.age \
  --identity - < key.txt
```

A name alone is looked for in `BACKUP_DIR`. The archive is checked first (each file against the size and SHA-256 its
manifest lists), and refused, with nothing changed, when it does not match. It is read as a stream, so nothing of a
sealed one is written in plain but the files it holds. What `DATA_DIR` held is moved into
`DATA_DIR/before-restore-<time>/`, never deleted; delete it once the restored service runs as it should. The
backups' folder stays in place. A restore that fails part way (a full disk) puts back what was there and says so.
Restoring needs the service stopped: it refuses while another process has the database open.

Without the service, an archive opens by hand. Delete what its manifest (`backup-manifest.json`) names under
`skipped` after: files that shrank while they were packed, padded with zeros. Leave the keys member out, as below:
it holds the saved API keys in plain text.

```bash
tar --zstd -xf backup-20261121-030000.tar.zst
age -d -i key.txt backup-20261121-030000.tar.zst.age | zstd -d | tar -xf - --exclude backup-keys.json
```

## Example usage

These leave the key out. With `API_KEY` set or a client key made, pass
`headers={"Authorization": "Bearer <key>"}` too.

### Text Generation
```python
import requests

response = requests.post("http://localhost:8000/inference", json={
    "model_id": "Qwen/Qwen2.5-0.5B-Instruct",
    "task": "text-generation",
    "input": {"text": "The future of AI is", "max_length": 50, "temperature": 0.8},
})

print(response.json()["result"]["text"])
```

### Text Classification
```python
response = requests.post("http://localhost:8000/inference", json={
    "model_id": "AnkitAI/Sensible-ModernBERT-Sentiment-Analysis",
    "task": "text-classification",
    "input": {"text": "I love this movie!"},
})

print(response.json()["result"]["label"])
```

With labels of your own, no training needed (a zero-shot NLI model reads each label against the text;
`"multi_label": true` scores each label on its own):

```python
response = requests.post("http://localhost:8000/inference", json={
    "model_id": "MoritzLaurer/deberta-v3-base-zeroshot-v2.0",
    "task": "zero-shot-classification",
    "input": {"text": "The striker scored twice in the second half.", "labels": ["sports", "politics", "science"]},
})

print(response.json()["result"]["scores"])
```

### Entities and personal data
```python
response = requests.post("http://localhost:8000/inference", json={
    "model_id": "dslim/distilbert-NER",
    "task": "token-classification",
    "input": {"text": "Anna Berg from Acme Corp met John Smith in São Paulo."},
})

print(response.json()["result"]["entities"])
# [{"label": "PER", "text": "Anna Berg", "start": 0, "end": 9, "score": 0.999}, {"label": "ORG", ...}, ...]
```

Every model of the task answers in that shape, so switching is a matter of the model ID: any token classifier on
the Hub works, with BIO, BIOES or plain tags (a personal-data model, one in another language). A text is read in
overlapping windows of up to 256 tokens, so any length works. Offsets count Unicode code points (JavaScript strings
count UTF-16 units: use `Array.from(text)`). `patterns:pii` is rules, not a model: email addresses, phone numbers
(international with `+`, or North American), IBANs and card numbers (their check digits verified) and IP addresses,
from `src/models/families/patterns/pii.json`; a set of your own is another JSON file there, named by
`patterns:<file name>`. A model finds names and places and the rules find numbers, so for personal data ask both.

### Question Answering
```python
response = requests.post("http://localhost:8000/inference", json={
    "model_id": "deepset/tinyroberta-squad2",
    "task": "question-answering",
    "input": {"question": "What is the capital of France?", "context": "The capital of France is Paris."},
})

print(response.json()["result"]["answer"])
```

## Images and audio in chat

`/v1/chat/completions` takes OpenAI's content parts. Images must be inline
base64 data URLs (PNG, JPEG, WebP or GIF); the server never fetches a URL a
client names. Audio is `input_audio` (base64 WAV or MP3).

```bash
IMG=$(base64 < cat.png | tr -d '\n')
curl localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "Qwen/Qwen3-VL-2B-Instruct",
  "messages": [{"role": "user", "content": [
    {"type": "text", "text": "What is in this picture?"},
    {"type": "image_url", "image_url": {"url": "data:image/png;base64,'"$IMG"'"}}
  ]}]
}'
```

A chat goes to the `vision-language` task when its model is registered for
it, or when it holds images or audio and no model file claims the model (the
generic `ImageTextToTextModel` then serves any Transformers vision-language
model from the Hub). A model that only does text generation answers 400.

## Tools and JSON replies

`/v1/chat/completions` takes OpenAI's `tools` (function definitions),
`tool_choice` (`none`, `auto`, `required` or a named function) and
`response_format` (`json_object`, or `json_schema` with a schema). A reply
that calls a function ends with `finish_reason: "tool_calls"` and the calls
in `message.tool_calls`; send the result back as a `tool` message, as with
OpenAI. A JSON reply is checked (and, with a schema, validated) before it is
returned.

```bash
curl localhost:8000/v1/chat/completions -H 'Content-Type: application/json' -d '{
  "model": "Qwen/Qwen2.5-0.5B-Instruct",
  "messages": [{"role": "user", "content": "What is the weather in Oslo?"}],
  "tools": [{"type": "function", "function": {
    "name": "get_weather", "description": "Current weather in a city",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}, "required": ["city"]}
  }}]
}'
```

How it works: a model whose chat template takes tools (Qwen, Granite, Llama
3, Mistral, SmolLM, ...) gets them in that format and answers in the format
it was trained on; any other model gets the functions, or the schema, as an
instruction in the system prompt. The reply is then parsed for calls in the
common formats (`<tool_call>`, Granite's `<|tool_call|>`, Mistral's
`[TOOL_CALLS]`, or a bare JSON call) or for the JSON value. A model server
(vLLM, llama.cpp) does all of this itself. Decoding is not constrained, so a
model that does not comply gets a `502`: the JSON was missing or did not
match the schema. Small chat models call tools reliably when there are few
of them; `tool_choice: "required"` or a named function helps. Streamed
replies with tools or a response format arrive in one chunk at the end, since
calls and JSON can only be told from the whole reply. These are
text-generation features; vision-language models answer 400.

## Completions, log probabilities and token counts

Every reply from `/v1/chat/completions` carries OpenAI's `usage`
(`prompt_tokens`, `completion_tokens`, `total_tokens`) when the model counts
tokens: in-process models always do, model servers pass on what they report
(a streamed reply gets them in its last chunk, and `stream_options:
{"include_usage": true}` adds OpenAI's closing chunk as well). `finish_reason`
is `length` when the reply used every token `max_tokens` allowed. `stop`
(a string or up to 8) ends the reply before the first match. The playground
shows each reply's token count and tokens per second.

`POST /v1/completions` is the legacy prompt form, which evaluation harnesses
use: `prompt` is a string, a list of strings, or token IDs (one list, or a list
of lists), and each prompt comes back as one choice. `logprobs: n` returns
each generated token's log probability with its `n` most likely alternatives
(`0` for the chosen token alone), and `echo: true` scores the prompt's tokens
too, which is how lm-evaluation-harness measures the likelihood of each
answer to a multiple-choice question (`max_tokens: 0` then generates nothing).
`logprobs` has OpenAI's `tokens`, `token_logprobs`, `top_logprobs` and
`text_offset`. Streaming works for one text prompt without `logprobs` or
`echo`; `n` above 1 and `suffix` are refused.

```bash
# Score the continuation " Paris" after the context, token by token
curl localhost:8000/v1/completions -H 'Content-Type: application/json' -d '{
  "model": "Qwen/Qwen2.5-0.5B-Instruct",
  "prompt": "The capital of France is Paris", "max_tokens": 0, "echo": true, "logprobs": 1}'

# lm-evaluation-harness against this server
lm_eval --model local-completions --tasks hellaswag \
  --model_args model=Qwen/Qwen2.5-0.5B-Instruct,base_url=http://localhost:8000/v1/completions,tokenizer_backend=huggingface
```

In-process models answer these through `generate()` with the logits kept, and
one forward pass over the prompt for `echo`; a model server gets the request
as its own `/v1/completions` (vLLM and llama.cpp support both fields). The
same fields exist on the `text-generation` task (`tokens`, `logprobs`, `echo`,
`stop`) for `POST /inference`.

## Embeddings, reranking, transcription and model status

`POST /v1/embeddings` takes OpenAI's request (`input` is a string or a list
of strings; `encoding_format` `float` or `base64`) and returns one
L2-normalized vector per input; `dimensions` keeps each vector's first values,
normalized again, which suits models trained to be shortened (EmbeddingGemma,
Qwen3-Embedding: Matryoshka). Any model sentence-transformers loads works,
run as its repo declares: its pooling (mean for all-MiniLM, CLS for BGE,
the last token for Qwen3-Embedding) and any layer after it. A plain Hub
encoder that declares none is pooled by mean.

```bash
curl localhost:8000/v1/embeddings -H 'Content-Type: application/json' \
  -d '{"model": "ibm-granite/granite-embedding-small-english-r2", "input": ["A cat sits on the mat.", "Markets fell."]}'
```

`POST /v1/rerank` takes Cohere's and Jina's request (`query`, `documents` as
strings or `{"text": ...}`, optional `top_n` and `return_documents`) and
returns the documents' indexes with a `relevance_score`, best first. Any
reranker sentence-transformers' CrossEncoder loads works: cross-encoders
(BGE reranker, GTE reranker, MiniLM MS MARCO) and LLMs that answer whether a
document is relevant (Qwen3-Reranker, with the instruction its config
gives). The scores are probabilities, whatever the model's config says, so a
threshold holds across requests.

```bash
curl localhost:8000/v1/rerank -H 'Content-Type: application/json' -d '{
  "model": "BAAI/bge-reranker-v2-m3", "query": "How do I reset my password?",
  "documents": ["Open Settings and choose Reset password.", "Our office hours are 9 to 5."], "top_n": 1
}'
```

Most embedding and rerank models need no settings: their repos say how they
run. One that does gets a [model server](#model-servers) entry with an
in-process (`hub`) backend, and is named by the entry's ID. `revision` pins
a branch, tag or commit of the repo, and `max_length` cuts what the model
reads of each text or pair: BGE reranker v2 reads up to 8K tokens, and
reading 512 is much faster on long documents.

```toml
[models."bge-reranker"]
task = "rerank"
hub = "BAAI/bge-reranker-v2-m3"
max_length = 512
```

A repo that needs its own Python code to load (GTE multilingual) is refused
unless `TRUST_REMOTE_CODE_MODELS` lists it, since that code runs in this
process.

`POST /v1/audio/transcriptions` takes OpenAI's multipart upload (`file`,
`model`, optional `language`, `prompt`, `temperature`, and `response_format`).
Whisper and other Transformers speech models work; audio longer than 30
seconds is done in chunks. WAV, MP3, FLAC and OGG are decoded with soundfile,
no ffmpeg needed. Uploads are limited by `MAX_AUDIO_BYTES`.

```bash
curl localhost:8000/v1/audio/transcriptions -F model=UsefulSensors/moonshine-base -F file=@talk.mp3
```

`response_format` is `json` (the text) or `text` for any model. `verbose_json`
adds the language, the audio's length and the timed segments, and `srt` and
`vtt` give subtitles, a cue per segment. Those three need a model that times
what it hears: Whisper (by segment) or a CTC model such as wav2vec2 (by word).
Others answer 400. Whisper also says which language it heard when none was
given, as an ISO-639-1 code (OpenAI writes the language's name). Through
`POST /inference`, ask for the segments with `"timestamps": true`.

```bash
curl localhost:8000/v1/audio/transcriptions -F model=openai/whisper-small -F file=@talk.mp3 -F response_format=srt
```

All three are tasks like the others (`embedding`, `rerank`, `speech-to-text`),
so `POST /inference` takes them too, and a model server can serve them (see
below).

`GET /v1/models` gives each model a `status`: `loaded`, `loading` or
`unloaded`, so clients can prefer a model that needs no cold start. The
playground lists loaded models first.

The playground's Chat draws a reply as Markdown (GitHub's, with tables and
task lists), and a fenced block in the language `chart` as a chart: a view's
bar, line or pie display (see Views and dashboards) beside the rows it draws.
The chart button next to the system prompt adds to it how a model writes one:

````markdown
```chart
{"type": "bar", "title": "Sales", "x": "month", "y": ["sales"],
 "rows": [{"month": "Jan", "sales": 120}, {"month": "Feb", "sales": 150}]}
```
````

A pie names `label` and `value` instead of `x` and `y`. A block that is not
such a chart shows as its text, with what is wrong with it.

## Tables: workspaces of JSON rows

`/db` stores plain JSON rows in tables, grouped in workspaces, in
[DuckDB](https://duckdb.org), **embedded** in this process: no separate
database server. It is one file, `toolkit.duckdb` in `DATA_DIR` (see
Backups), opened on the first request that needs it. Embedded means one
process: a second one cannot open the same file. DuckDB shares
memory with the models; `DATABASE_MEMORY` (default `1GB`) caps what it uses.
Its full-text extension is downloaded on the first start (the image has it
already); after that the service turns off DuckDB's reading of other files,
so SQL sent to it reads only the database.

The `default` workspace is
always there: it cannot be deleted, though its tables can, one by one. An
admin creates other workspaces, each with an optional label that says what
it holds, and tables, and edits each table's schema, in the dashboard's
**Data** section (`/admin#/data`), which also lets you browse, filter, sort,
edit and delete rows. Clients write to `/db/<workspace>/<table>`; a table
also appears on its first write. A row is any JSON object with a string
`id`, within its table's schema, which is empty (anything goes) until an
admin declares one. In the database a workspace is a schema of its name and a
table a table in it: each declared field is a column of its type, and the
fields a table does not declare are kept together in its `_rest` column, as
JSON; SQL reads them as `_rest->>'field'` (below). Names compare ignoring
case, as DuckDB compares them, so `People` and `people` are one name, and
workspace names DuckDB keeps (`main`, `toolkit`, `fts_...`) are refused.
Each table and workspace reports its `size_bytes`, an estimate of the room it
takes in the database (DuckDB compresses its columns and shares its blocks):
an empty table takes none, and deleting rows frees room for later writes
without shrinking the file. A bucket's `size_bytes` counts its rows, not its
files' bytes, which are kept apart in `DATA_DIR/files` (below) and add up to the
sum of its rows' `size`.

```bash
curl -X POST localhost:8000/db -H 'Content-Type: application/json' \
  -d '{"name": "shop", "label": "Web shop catalogue"}'
curl -X PUT localhost:8000/db/shop/products/p1 -H 'Content-Type: application/json' \
  -d '{"name": "Milk", "price": 1.2, "tags": ["dairy", "sale"]}'
curl 'localhost:8000/db/shop/products?tags=sale&_sort=-price&_limit=50'
# An operator after the field compares: the products from 1 to under 5, not sold out
curl 'localhost:8000/db/shop/products?price:gte=1&price:lt=5&status:ne=sold_out'
# One of a list's values, written as JSON
curl -G localhost:8000/db/shop/products --data-urlencode 'status:in=["new","sale"]'

# Rows need no workspace of their own: default is always there
curl -X PUT localhost:8000/db/default/notes/n1 -H 'Content-Type: application/json' -d '{"text": "hi"}'

# A new label, or none (null); and the list with the service's own too (admin key)
curl -X PATCH localhost:8000/db/shop -H 'Content-Type: application/json' -d '{"label": "Shop, 2026"}'
curl 'localhost:8000/db?all=true'
```

| Endpoint | Body | Response |
|---|---|---|
| `GET /db` | | `{workspaces, next?}`: a page (`_limit` ≤ 1000, `_cursor`) of the workspaces by name, each with its label and its tables and edge types by name and kind (`{name, graph, bucket, vector, kept}`), from memory, so it costs the same however many tables there are; `?all=true` (admin) adds the service's own |
| `POST /db` (admin) | `{name, label?}` | `201` + the workspace; `409` if it exists |
| `GET /db/{ws}` | | `{name, label, created, managed, size_bytes, tables: [{name, count, size_bytes, strict, graph, bucket, vector, fields, kept}], edges: [{name, count, size_bytes}]}`: its tables counted and sized; a bucket's remote and its copy are `GET /db/{ws}/{bucket}/_remote`'s |
| `PATCH /db/{ws}` (admin) | `{label}` | `200` + the workspace; a label is 1 to 200 characters, `null` clears it |
| `POST /db/{ws}` (admin) | `{name, fields?, strict?, graph?, bucket?}` | `201` + the empty table (a graph table unless `graph: false`; a bucket of files with `bucket: true`, below); `409` if it exists |
| `DELETE /db/{ws}` (admin) | | `204`; drops every table in it (a bucket with its files); `403` for `default` and for one that holds kept tables |
| `POST /db/{ws}/_transaction` | `{puts?: {table: rows}, deletes?: {table: ids}, edges?, delete_edges?}` | `204`; all applied, or none |
| `GET /db/{ws}/{table}` | | `{rows, next?}`; see the parameters below |
| `GET /db/{ws}/{table}/_count` | | `{count}`; takes the same filters and `_search` |
| `GET /db/{ws}/{table}/_export?_format=csv` | | every row the filters and `_search` select, as a CSV, (`jsonl`) JSON Lines or (`parquet`) Parquet file (below) |
| `POST /db/{ws}/{table}/_import` (admin) | a CSV, TSV, JSON Lines, JSON or Parquet file | `202` + the import's task (below) |
| `POST /db/{ws}/{table}` | row | `201` + the row, with `Location`; a missing id is made (UUIDv7); `409` if taken |
| `DELETE /db/{ws}/{table}` (admin) | | `204`; drops the table (a bucket with its files) |
| `GET /db/{ws}/{table}/_schema?_sample=500` | | `{fields, strict, observed}` |
| `PUT /db/{ws}/{table}/_schema` (admin) | `{fields, strict?}` | `200` + the schema; `400` if rows there now do not fit |
| `POST /db/{ws}/{table}/_bulk-get` | `{ids}` | `{rows}` in the order asked; missing ids left out |
| `PUT /db/{ws}/{table}/_bulk` | `{rows}` | `204`; upserts, all or none |
| `POST /db/{ws}/{table}/_bulk-delete` | `{ids}` | `204`; all or none |
| `POST /db/{ws}/{table}/_search` | `{vector \| text, k?, filters?, q?, hybrid?, rerank?}` | `{results: [{row, distance?, score?}], tokens?}`: the rows nearest, for a table with a vector field (below) |
| `GET /db/{ws}/{table}/{id}` | | the row, or `404` |
| `PUT /db/{ws}/{table}/{id}` | row | `201` created or `200` replaced, + the row |
| `PATCH /db/{ws}/{table}/{id}` | partial row | `200` + the merged row, or `404` |
| `DELETE /db/{ws}/{table}/{id}` | | `204`, also when there was no row |

Everything without "(admin)" takes the client key, except in the
service's own data (`evals`, `tasks`, `enrichers`, `playground`). Those
are not workspaces:
`GET /db` lists them only with `?all=true`, which takes the admin key, with
`managed` naming what keeps each (it is `null` for a workspace). They need
the admin key for every request, and are read-only here. A workspace can also
hold *kept tables*: tables a part of the service makes there and keeps,
whose names start with a prefix it reserves (the evidence ledger's
`evidence_`). `GET /db` names what keeps
each as its `kept` (`null` for the others). Like the service's own data,
they are read with the admin key only and are read-only here: a write
gets `403` naming what keeps the table, as does deleting a workspace that
holds one, and `_graph` draws one only when `_table` names it. The list takes
`field=value` filters, which must all hold; a list field matches when it
holds the value. On a declared field (and `id`) the value is read as the
field's type. On other fields it is JSON when it parses as a number, `true`,
`false` or `null` (quote text that looks like one: `code="30"`), else text. An
operator after the field, with a colon, compares instead: `field:gt`, `:gte`,
`:lt` and `:lte` take a number or a text (an ISO date compares in its order,
`day:gte=2026-01-01`), as the field's type on a declared one, else with the
rows' values of the same kind; `field:ne` is not equal, and keeps the rows
without the field; `field:in` takes a JSON list of up to 100 values and keeps
the rows equal to one of them. The count, the export, a vector search's `filters` and a
view's take them too (`"price:gte": {"$param": "least"}`). `_sort` takes
comma-separated fields, `-field` for descending (default: `id`, or the best
match first with `_search`); `_limit` takes 1 to 1000 (default 100); `_cursor`
takes the previous page's `next`. `_search` finds words in the table's
full-text fields, and `_expand` follows refs, here and on one row's `GET`
(both below).
`PATCH` is [JSON Merge Patch](https://www.rfc-editor.org/rfc/rfc7396): `null`
removes a field, and objects merge. Bulk requests and transactions take up
to 1000 rows and ids.

**Schemas.** A table's schema lists fields, each
`{name, type, list?, required?, indexed?, unique?, fulltext?}`:

- `type`: `string`, `integer`, `number`, `boolean`, `object` (a JSON
  object) or `any`; with `list: true`, a list of that type, and
  `field=value` finds rows whose list holds the value. Or `ref`, the id of
  a row of another table of the workspace (`to`), which joins the two
  (below). Or `vector`, a table's one field of numbers searched by
  nearness, with options of its own (below).
- `required`: every row has it, not null. Otherwise it may be left out.
- `indexed`: filters and sorts on it use an index instead of reading every
  row. Worth it for the fields clients filter or sort on in big tables; only
  `string`, `integer`, `number` and `boolean` fields can be indexed.
- `unique`: no two rows hold the same value (`409`); rows without it are
  fine. Implies `indexed`; not for lists.
- `fulltext`: its words are searchable with `_search`. Only for a `string`
  field that is not a list, and not with `indexed` (a filter on it still
  works, by reading the rows).

**Full-text search.** A table's full-text fields share one index, so a
search finds its words across them:

```bash
curl -G localhost:8000/db/notes/reports --data-urlencode '_search=phish* "login page" -test' --data-urlencode status=open
```

Every word must be in the row, in any of its full-text fields, case aside. A
`"quoted phrase"` must be there as written, `-word` or `-"phrase"` must not,
and `word*` finds words starting so. The index splits text on spaces and most
punctuation, but keeps a domain, a version or an address whole
(`site.example.com`, `v1.2`, `10.0.0.1`): search it whole, or with `*` after
its start. Accents and case aside, words are matched as written: no stop
words are dropped and none is stemmed. `field=value` filters still apply, the
best match comes first (BM25) unless `_sort` says otherwise, and `_count`
takes `_search` too. A table without a full-text field answers `400`.
Marking a field full-text indexes the rows already there, and the
dashboard's table page then has a search box (for a graph table too). The
index (DuckDB's `fts`) is built again by a search when rows changed since,
unless it was a moment ago; until then the rows written since are found by
reading them for the words, so a row is found as soon as it is written, and
comes first, unscored.

`strict: true` also refuses fields the schema does not declare. Writes that
break the schema get `400`. The service checks rows itself because DuckDB
would silently convert (`2.7` into an integer column would be stored as
`3`). `PUT _schema` replaces the whole schema: it first checks the rows
already there against what it adds, and if any break it, answers `400`
naming a few and changes nothing; then it builds the table again with its new
columns, in one transaction. Fields left out lose their rules and index,
never their values, which go among the undeclared ones; a field declared now
takes the values the rows hold under its name. It never changes whether the
table is a graph table (below). `GET _schema` also returns `observed`: which
fields the newest rows hold, in how many, with which types; the dashboard
shows it beside the declared fields, with a button to declare each. A whole
number in a `number` field reads back whole (`3`, not `3.0`). A list field
can be `indexed`, but DuckDB indexes no list: its filters read the rows.
`id` is built in: a string, indexed and unique.

Names are letters, digits and single underscores, starting with a letter.
Ids are strings without `/`. The ids `POST` makes are UUIDv7 as 32 hex
digits: they sort in creation order, so lists (sorted by `id` unless
`_sort` says otherwise) show rows oldest first, and new rows go at the end of
the `id` index rather than all over it. The first 12 digits are the creation
time in milliseconds, so anyone who sees an id can tell when its row was made. Neither may start with `_`, which marks the
API's own path segments and parameters (`_count`, `_bulk`, `_limit`...), so
they never collide with a table or a row. The routes live under `/db`
rather than at the root, so a workspace can never shadow `/admin`, `/v1` or
the others.

### Importing and exporting rows

An admin imports a file of rows into a table: a CSV (or TSV) whose first line
names its columns, JSON Lines (an object a line), a JSON array of objects, or
Parquet. A text file is UTF-8 (a byte order mark before it, as Excel's "CSV UTF-8" writes,
is left out), read as a training job and a data file's summary read it: the
same delimiter, a header's names trimmed (one with a column of no name, or two
of one name, is refused), and a JSON file either an array or an object a line.
The file is streamed to disk, then a task of the kind `import` writes it a
batch at a time, each row checked as any write is; the table is made by its
first rows if it is not there. A CSV's cells are text: a declared field's is
read as its type (`true`/`false`/`1`/`0`/`yes`/`no` for a boolean, JSON for a
list or an object), another's as a filter reads it, so `n=3` finds the row
whose cell said 3 (a JSON list or object is one, `"30"` quoted is the text), and
an empty cell is no value. In a `;` file whose numbers
are written with a decimal comma, as many locales save one, `1,5` is the
number 1.5 (`1.234,5` stays text). Column names become field
names (`First Name` is `First_Name`); a column `id` is the row's id (`ID` is a
field like any other). A JSON row's `id` that is a number is its text (`5` is
`"5"`), as a Parquet row's is. A row with
an id replaces the row of that id; one without gets a new one, in the file's
order. A row that does not fit is skipped, and the task's result counts the
rows `written` and `skipped`, with the first `errors` by line. An import the
service stopped under goes on from its last batch at the next start, writing
no row twice. Files are at most `MAX_FILE_BYTES`. The table's page in **Data**
has Import, and CSV, JSON Lines and Parquet to export the rows its filters
show.

A Parquet file's rows are taken as JSON rows are, each value as its column's
type gives it (the import route's docs say how each type reads). A Parquet
export has the CSV's columns, each of one type, and is made whole in the
system's temporary folder before it is sent; a table with two fields whose
names differ only in case (`Name` and `name`) exports as JSON Lines, not
Parquet.

```bash
# Import (admin key): the format from the Content-Type, or _format=csv|tsv|jsonl|json|parquet
curl -X POST localhost:8000/db/shop/products/_import -H 'Content-Type: text/csv' --data-binary @products.csv
# Its task: status, progress, then {written, skipped, errors}
curl 'localhost:8000/queue?kind=import&ref=shop/products&limit=1'

# Export (a client key that reads the table may): every row the filters select, by id, a page at a time
curl -o cheap.csv 'localhost:8000/db/shop/products/_export?price:lt=5'
curl -o all.jsonl 'localhost:8000/db/shop/products/_export?_format=jsonl'
curl -o all.parquet 'localhost:8000/db/shop/products/_export?_format=parquet'

# An export imports back as its rows into a table of the same schema: give the copy products' fields first
# (here name and price), then import the export into it
curl -X PUT localhost:8000/db/shop/products_copy/_schema -H 'Content-Type: application/json' \
  -d '{"fields": [{"name": "name", "type": "string"}, {"name": "price", "type": "number"}]}'
curl -o all.csv 'localhost:8000/db/shop/products/_export'
curl -X POST localhost:8000/db/shop/products_copy/_import -H 'Content-Type: text/csv' --data-binary @all.csv
```

A CSV export's header is `id`, the declared fields, then the others the rows
hold; a list or an object is its JSON, a field with no value an empty cell.
Imported into a table of the same schema, an export is the same rows. Into one
without that schema, a declared field's cells are read as an undeclared field's:
a declared text `30`, written as it is, comes back as the number 30. A text in
an undeclared field that the import would read as something else is written as
its JSON (`"30"`, `"true"`, `"[1, 2]"`), which the import reads as that text, as
a filter does; a declared text field's cells are written as they are. What a CSV
does not bring back: an empty text, which comes back as no value, as a null
does; a field whose name the import changes; and the vectors, which neither
format holds (a vector field with a model embeds the rows again as they are
written). A name comes back as it is only when it is ASCII letters, digits and
`_`, starts with a letter, does not end with `_` and is at most 120 characters;
any other is renamed as the import names columns (`First Name` is `First_Name`,
`x_` is `x`, `2024` is `f_2024`, `é` is `f_`), and an export with two names that
become one (`x` and `x_`, `a b` and `a_b`) is refused whole by the import. JSON
Lines brings every row back as it was, whatever its names, and so does Parquet,
but that an undeclared field holding both whole numbers and fractions has its
whole numbers back as `2.0`.

An export is data: a cell that looks like a spreadsheet's formula (`=SUM(A1)`)
is written as it is, and a spreadsheet that opens the file may run it.

### Refs: tables joined by their rows' ids

A field of type `ref` holds the id of a row of another table of the same
workspace, named by `to`, or with `list: true` a list of ids. Declaring it is
all it takes to join the two tables:

```bash
J='Content-Type: application/json'
curl -X POST localhost:8000/db/shop -H "$J" -d '{"name": "customers", "fields": [{"name": "name", "type": "string"}]}'
curl -X POST localhost:8000/db/shop -H "$J" -d '{"name": "orders", "fields": [
  {"name": "customer", "type": "ref", "to": "customers", "required": true},
  {"name": "status", "type": "string"}]}'
curl -X POST localhost:8000/db/shop -H "$J" -d '{"name": "items", "fields": [
  {"name": "order", "type": "ref", "to": "orders", "on_delete": "cascade"},
  {"name": "qty", "type": "integer"}]}'

curl -X POST localhost:8000/db/shop/customers -H "$J" -d '{"id": "c1", "name": "Ada"}'
curl -X POST localhost:8000/db/shop/orders -H "$J" -d '{"id": "o1", "customer": "c1"}'
curl -X POST localhost:8000/db/shop/orders -H "$J" -d '{"id": "o2", "customer": "nobody"}'
# 400: customer of orders row 'o2': customers has no row 'nobody'

# The order with its customer and its items: _expand follows a ref forward by its name, back by table:field
curl 'localhost:8000/db/shop/orders/o1?_expand=customer,items:order'
# {"id": "o1", "customer": "c1", "_expand": {"customer": {"id": "c1", "name": "Ada"}, "items:order": [...]}}
```

- **Writes.** Every id a write leaves in a ref field must be a row that is
  there when it commits (`400` otherwise). Checked at the end, so one
  `_transaction` can write a customer and the orders naming it in any order.
- **Deletes.** `on_delete` says what deleting a row does to the rows naming
  it: `restrict` (the default) refuses the delete with `409` naming a few of
  them, `unset` takes the id out (the field becomes null, or the id leaves the
  list), `cascade` deletes them too, and what refers to them in turn. One
  delete makes 10,000 such deletes and changes at most (`413` past that:
  delete them first, in batches). Delete both in one `_transaction` and `restrict` is satisfied. A list of refs is
  not cascaded, and a required ref is not unset. A table another table's ref
  names cannot be dropped (`409`) until that field goes; dropping the
  workspace drops them all.
- **Reads.** `_expand` takes comma-separated paths: a ref field gives the row
  it names (a list of rows for a list), `table:field` the rows of that table
  whose ref names this row (the 100 lowest ids; the row's `_expand_more` names
  a step that had more, which `GET /db/shop/items?order=o1` pages), and a dot
  goes on (`items:order.product`, three steps at most). What is found goes
  under `_expand`, so the ref field keeps its id. A read that would expand to
  more than 10,000 rows is refused (`413`).
- A single ref is indexed; a list of refs cannot be, so its lookups read the
  table. `field=value` filters on a ref as on a string, and a view's SQL joins
  on it as on any column. A ref cannot name a bucket or a kept table.
- Refs are for "belongs to": an order and its customer. A many-to-many link is
  a list of refs, or a table of two refs when the link has data of its own.
  Graph edges (below) are for links of any table to any other, with
  properties, followed several hops deep.
- **In /admin.** The Data section's schema editor calls a ref field a *table
  ref*: picked as a field's type, it asks whether a row names one row or
  several, of which table, and what deleting one of them does, in words. A
  table's rows show the name of each row a ref names (its `name`, `title` or
  `label`, else its first text field), a link that opens that row, and a
  column for each ref of another table naming them, how many of its rows name
  each, a link to those rows. A row's editor lists its refs under the JSON,
  each set by picking from the rows of its table, and the rows naming it. The
  workspace page's **Diagram** draws its tables with their fields, a line for
  each table ref from its field to the table it names, and its relationships
  dashed.

### Actions: a table's named writes

Beside its CRUD, a table can declare actions: what a client may do to its
rows beyond writing them whole, such as counting a view, publishing a draft,
renaming, or sending a form. The admin writes them as JSON; a client runs one
by name. A key granted only actions changes rows only as they say.

```bash
J='Content-Type: application/json'
curl -X POST localhost:8000/db/blog -H "$J" -d '{"name": "posts", "fields": [
  {"name": "title", "type": "string"}, {"name": "status", "type": "string"},
  {"name": "views", "type": "integer"}, {"name": "published_at", "type": "integer"}]}'
curl -X PUT localhost:8000/db/blog/posts/_actions -H "$J" -d '{"actions": {
  "view": {"inc": {"views": 1}},
  "publish": {"if": {"status": "draft"}, "set": {"status": "published", "published_at": {"$now": true}}},
  "rename": {"set": {"title": {"$param": "title"}}},
  "draft": {"create": true, "set": {"title": {"$param": "title"}, "status": "draft", "views": 0}}}}'

curl -X POST localhost:8000/db/blog/posts/_actions/draft -H "$J" -d '{"params": {"title": "Hello"}}'
# 201 {"id": "0193…", "title": "Hello", "status": "draft", "views": 0}
curl -X POST localhost:8000/db/blog/posts/0193…/_actions/view
curl -X POST localhost:8000/db/blog/posts/0193…/_actions/rename -H "$J" -d '{"params": {"title": "Hi"}}'
curl -X POST localhost:8000/db/blog/posts/0193…/_actions/publish
curl -X POST localhost:8000/db/blog/posts/0193…/_actions/publish
# 409: Row '0193…' does not meet the action's condition (status='draft')
```

- An action **sets** fields (`set`, merged into the row as a PATCH is: null
  removes one) or **adds** to them (`inc`, declared integer or number fields
  only; a field with no value counts from 0), on a row that meets its `if`
  (filters as the list takes them, `status` or `price:gte`), else `409`.
- With `"create": true` it **makes** a row instead: the one its `set` says,
  run with `POST .../{table}/_actions/{name}` (no row id), answered `201`.
  Without an `id` in `set` the row gets a UUIDv7, as an insert does; an `id`
  from a parameter makes a row once (`409` after), so a `votes` table whose
  ids are `post:voter` counts each voter once (`GET .../votes/_count?post=p1`).
  A create has no `if` or `inc`, and sets every required field.
- `{"$param": "name"}` is a value the run gives, as `{"params": {...}}`:
  required, and of the type of the field it goes into (`400` naming a bad
  one). `params`, a JSON Schema of an object as a view's, is needed only to
  say more of one: its bounds (an `inc` by a parameter may want a `maximum`),
  a default, its values, or that it may be left out, which leaves out what
  holds it. `GET .../_actions` answers each action's parameters whole, in
  `params`. `{"$now": true}` is the time of the run, in seconds (whole ones
  for an integer field).
- An action is checked against the table when it is saved, and `400` names
  one that could never run: a value that does not fit its field, a field a
  strict table lacks, a create that leaves out a required field, a parameter
  used where values of two types go. A schema put keeps the actions and is
  refused only while an `inc` would add to a field no longer a number, so a
  field can be added, made required or renamed first, and the actions
  changed after (a run of one left behind is a `400` naming what is wrong).
- An action that only adds leaves the row its write number, so a workflow
  that reads only new rows does not take a counted row again. A table's
  actions run one at a time, and one that meets another write of its row
  runs again, so no count is lost.
- A client key runs them when granted `act` on the table, or `act:<name>`
  for one (`{"blog.posts": ["read", "act:view"]}`); one that changes a row
  takes `read` too, as the row is answered, and a create does not. So a key
  may count views, or send forms, without being able to write the rows.
- **In /admin.** A table's **Actions** tab edits them as JSON, and tries one;
  a row's editor runs one on that row. A key's grants name the actions it
  may run beside **Act**.

### Vector fields: rows found by meaning

A table may have one field of type `vector`: a list of numbers per row,
which its own index searches for the rows nearest to a vector. With a
`model` and `from`, the vector is *embedded* from the row's `from` text
(a string field of the table) by that embedding model on every write that
sets the text, so clients send only the text, and a search can be a text
too:

```bash
# A table whose embedding is made from text (admin key); its dimensions are the model's
curl -X POST localhost:8000/db/default -H 'Content-Type: application/json' -d '{
  "name": "kb", "graph": false, "fields": [
    {"name": "text", "type": "string", "fulltext": true},
    {"name": "tenant", "type": "string", "indexed": true},
    {"name": "year", "type": "integer", "indexed": true},
    {"name": "tags", "type": "string", "list": true},
    {"name": "embedding", "type": "vector", "model": "ibm-granite/granite-embedding-small-english-r2", "from": "text"}]}'

# Rows, as for any table: every text is embedded, all of a write's in one batch
curl -X PUT localhost:8000/db/default/kb/_bulk -H 'Content-Type: application/json' -d '{"rows": [
  {"id": "r1", "text": "Refunds are issued within 14 days.", "tenant": "acme", "year": 2025, "tags": ["billing"]}]}'

# Search by meaning, among the rows the filters and the full-text words select
curl localhost:8000/db/default/kb/_search -H 'Content-Type: application/json' -d '{
  "text": "how do I get my money back?", "k": 5,
  "filters": {"tenant": "acme", "year": 2025}, "q": "refund*"}'
```

A vector field's options are `dimensions` (1 to 4096; with a model, left
out to take the model's, found by embedding a probe text when the field is
made), `similarity` (`COSINE`, the default, `DOT_PRODUCT` or `EUCLIDEAN`; each
number is a 4-byte float) and the optional `model` with `from`. A vector field is never a list, indexed, unique,
full-text or a filter. Without a model, a row carries its vector itself, as
a list of exactly `dimensions` numbers or `null`, and a search gives a
`vector`. With one, a row that sends the vector is refused (`400`: it is
embedded from its text), a row without the text gets `null`, and a `PATCH`
embeds the text it sets; a model outside `ALLOWED_MODELS` is refused
(`403`) when the field is made, on writes and on searches by text.

With a model, two more options say what goes before the texts it embeds:
`document_prompt` before each row's text and `query_prompt` before a
search's (`""` for none). Some models are trained with them and find worse
without: Qwen3-Embedding's query instruction, EmbeddingGemma's
`task: search result | query: `. Left out when the field is made, they are
the model's own, those its sentence-transformers config names `query` and
`document` (none for a model without any). A model whose prompts have other
names (Harrier's `web_search_query`) is refused (`400`, its prompts listed)
until the query prompt is given. The schema shows the prompts in effect. The
document prompt is in every stored vector, so it never changes; the query
prompt may, by a schema put with the field's new one, since only searches
use it.

`_search` takes a `vector` or a `text` (one of them), `k` (1 to 100,
default 10), `filters` (`{"field": value}`, all of which must hold, each
matched as the JSON value it is, of a declared field's type: `"30"` is a text,
where the list's `code=30` is a number, and `null` is a field with no value)
and `q` (words of the full-text fields, as the list's `_search`). The filters and the words apply during the search, which
compares the vector with every row they select (so it is exact), so `k` of
the rows they select come back when there are that many, nearest first, each
`{row, distance}`: the row without its vector, and the distance
by the field's similarity, lower nearer: for `COSINE` one minus the cosine
and for `EUCLIDEAN` the squared distance (`0` for both is the same vector),
for `DOT_PRODUCT` -(1 + the dot product) / 2, which runs from `-1` (the same
unit vector) to `0`. `tokens` says what the text took to embed. A row whose
text is longer than `MAX_INPUT_CHARS` is refused (`400`, naming it), as the
model would refuse the text. Lists, searches, bulk reads and the graph view
leave the vectors out, since a row's vector is hundreds of numbers;
`GET /db/{ws}/{table}/{id}` gives the row whole.

**Hybrid.** Meaning alone misses what words find well: a name, a code, a
rare term. On a table with full-text fields, `"hybrid": true` with a `text`
ranks by both: the nearest rows, and the rows whose full-text fields hold the
most and rarest of the text's words (any of them; the index scores them as
BM25 does), four times `k` of each, fused by reciprocal rank (a row scores
1 / (60 + its rank) in each list it is in). The best `k` come back, each with
its `score`; a row only the words found has no `distance`. `filters` and `q`
narrow both lists.

```bash
curl localhost:8000/db/default/kb/_search -H 'Content-Type: application/json' -d '{
  "text": "refund for order A-1043", "k": 5, "hybrid": true}'
```

There are no stop words, so a text of common words matches most rows, and
each is scored: over a table near `VECTOR_MAX_ROWS` that takes about half a
second (measured on 100,000 rows), against tens of milliseconds for rarer
words.

**Rerank.** A rerank model (the `rerank` task: a cross-encoder) reads the
text together with each row's and ranks better than nearness alone.
`"rerank": "<model>"` with a `text` has it read four times `k` rows found
(nearest, or hybrid; at most 100), the text against each row's `from` text,
and keeps the `k` it scores best, each with its `score` (0 to 1, comparable
across searches). It reads them in one batched pass: at `k` 10, 40 texts.
`tokens` counts its tokens too, and `ALLOWED_MODELS` holds for it as for any
model.

```bash
curl localhost:8000/db/default/kb/_search -H 'Content-Type: application/json' -d '{
  "text": "how do I get my money back?", "k": 5, "hybrid": true,
  "rerank": "Alibaba-NLP/gte-reranker-modernbert-base"}'
```

A view's `search` source takes `hybrid` and `rerank` too; its rows get the
score as `_score`, beside `_distance`.

The field's column is made when the field is. Its options never change,
but for the query prompt: to embed with another model, or to change the
dimensions, remove the field from the schema (its vectors go with it) and
add it again. A field with a model added to a table that has rows queues a
task that embeds them, a batch at a time and at low priority, so a client's
requests for the model go first; a row whose text is too long for the model
is left without, and counted. It goes on after a restart from where it was:

```bash
GET  /db/default/kb/_vectors        # {"missing": 1200, "task": {"status": "running", "message": "640 rows embedded", ...}}
POST /db/default/kb/_vectors/fill   # 202: queue it again (the one queued already, if one is)
```

The table's Schema view in `/admin` shows the same, with **Fill**. A table with a vector field holds
`VECTOR_MAX_ROWS` rows at most (default 100,000; `413` past it), as a search
compares every row: about 50 ms per 50,000 vectors of 384 numbers.

### Buckets: tables of files

A *bucket* is a table of files: a row per file, with its `name` (as
uploaded), `size`, `sha256`, `content_type`, `created` (seconds since the
epoch), `copied` (when it reached the bucket's remote, below) and, for a file
made smaller before it was sent, `original_sha256` and `original_size` (what
it was made from), and the file's bytes on disk, in `DATA_DIR/files`. An admin makes one with `bucket: true` and
no fields: a bucket's fields are fixed, and it is a plain table. A file may also have fields of its own, given with
its upload (`fields`, a JSON object: a `label`, a `source`), listed and filtered on as the others are. Its rows are
listed, filtered and counted as any table's, with the client key, but only
its file routes write them, so every row has its bytes: a row written
through `/db` (`PUT`, `PATCH`, `DELETE`, `_bulk`, `_transaction`, an edge)
is refused with `403`, and a schema put with `400`.

```bash
# A bucket (admin key)
curl -X POST localhost:8000/db/default -H 'Content-Type: application/json' -d '{"name": "scans", "bucket": true}'

# Upload: the body is the file's bytes, its Content-Type kept as the file's
curl -X POST 'localhost:8000/db/default/scans/_files?name=invoice-0042.pdf' \
  -H 'Content-Type: application/pdf' --data-binary @invoice-0042.pdf
# -> 201 {"id": "3f2a…", "name": "invoice-0042.pdf", "size": 48213, "sha256": "9b1c…",
#         "content_type": "application/pdf", "created": 1793750400.0}

# The list of files is the bucket's list of rows: newest first, or one by its hash
curl 'localhost:8000/db/default/scans?_sort=-created&_limit=50'
curl 'localhost:8000/db/default/scans?sha256=9b1c…'

# A file made smaller before it was sent (a photo re-encoded as WebP, as the /admin uploader does) says what it was
# made from, so the same photo sent again is found by its original's hash
curl -X POST 'localhost:8000/db/default/scans/_files?name=receipt.webp&original_sha256=5e0d…&original_size=4180112' \
  -H 'Content-Type: image/webp' --data-binary @receipt.webp
curl 'localhost:8000/db/default/scans?original_sha256=5e0d…'

# A file with fields of its own (a text, a number, or true or false; at most 20, none of the bucket's), found by them
curl -X POST localhost:8000/db/default/scans/_files --url-query name=tom.jpg --url-query 'fields={"label": "cat"}' \
  -H 'Content-Type: image/jpeg' --data-binary @tom.jpg
curl 'localhost:8000/db/default/scans?label=cat'

# Download it, or a part of it (206, with Content-Range)
curl -OJ localhost:8000/db/default/scans/_files/3f2a…
curl -H 'Range: bytes=0-1023' localhost:8000/db/default/scans/_files/3f2a… -o first-kb.bin

# Delete it: its row, then its bytes
curl -X DELETE localhost:8000/db/default/scans/_files/3f2a…
```

| Endpoint | Body | Response |
|---|---|---|
| `POST /db/{ws}/{bucket}/_files?name=` | the file's bytes | `201` + its row, with `Location`; `413` past `MAX_FILE_BYTES`; `404` for no such bucket, `400` for a table that is not one |
| `GET /db/{ws}/{bucket}/_files/{id}` | | the bytes, as an attachment named as uploaded; a `Range` gets `206`; `404` for no such file, or one whose bytes are missing from disk (it says so) |
| `DELETE /db/{ws}/{bucket}/_files/{id}` | | `204`, also when there was no file |

An upload streams to disk as it arrives, so a file never sits in memory;
`MAX_FILE_BYTES` (default 1 GiB) caps it, at once when the request's
`Content-Length` says it is too big, else when the body gets there. An
empty body is an empty file. A name is 1 to 255 characters without control
characters, and need not be unique: uploading the same file again adds a
second one, with its own id (files are not stored by hash). The id is made
by the service, 32 hex digits. A download carries the type the file was
uploaded with, but as an attachment, with `X-Content-Type-Options: nosniff`
and `Content-Security-Policy: sandbox`: an uploaded web page is saved, never
shown as a page of the service, where `/admin` keeps its key. A bucket is
kept until it is deleted: dropping it, or its workspace, deletes its files
too. Each file is `DATA_DIR/files/<workspace>/<bucket>/<id>`; a new bucket whose
folder already holds files, or whose name differs from another bucket's
folder only by case (one folder on macOS's disks), is refused (`409`).

In `/admin`, files are sent from a desk: see [The Desk](#the-desk-work-on-files-then-send-them). A bucket's Upload files opens one with the
bucket as their target.

### The Desk: work on files, then send them

A *desk* (`/admin#/desk`) is a board you work on files with before anything is sent. Drop files on it, or on any page of
`/admin`, or paste them (⌘V: a screenshot, files copied in the Finder): each is a card, and nothing leaves the browser
until you send it or run a step on it. The left column lists your desks, with a chat about the open one under them.

- **Versions.** The tabs over a card are its versions: Original, and what you add with the + beside them. An image can
  be Smaller, Smallest, Turned or Black and white; a video or a recording can be made smaller or trimmed. They are made in the
  browser, from the original each time. The panel's Version tab compares one with the original, side by side, and
  has the settings behind it (format, quality, frame, bitrate). Take the version off, in the same tab, removes it. The version whose tab is open is the one sent, kept with
  `original_sha256` and `original_size`, as above (what the browser says: the service does not check them).
- **Steps.** The + at a card's right, or a line drawn from it to the empty board, offers what can be made from it on a card of its
  own: read the text in a picture (OCR), describe it, transcribe a recording, take out a document's words, summarize,
  ask a question, find names, or make an image from a text. Pick the model once; the next step of that kind starts with
  it. The new card is joined to what it was made from, and says which model made it. Change the source, or what is
  asked, and it says it is out of date: press its arrow to run it again. Words you corrected on a step's card are
  yours: the steps after it read them as they are, and only running that very card writes over them (Put back, in the
  message that follows, undoes it). With several cards selected, Summarize, Ask and Make an image offer
  two ways: all together, on one card, or each on its own, a card from each. Draw more lines to a card to have it read
  more. The panel sets the model and the question of all the selected cards of a step at once, and runs them.
  Duplicate, in the panel, puts the same step beside it, not run yet: choose another model there to compare the two.
  A text longer than the service takes (`MAX_INPUT_CHARS`) is read from its start, and the card says so. Making images needs an entry of the task `image-generation` on a model server that
  answers `/v1/images/generations`.
- **Rows from texts.** Take fields out into rows reads each selected card by itself and gives one card with a row from
  each: invoices into a table, say. Write the fields in the panel, one on each line, as `name (kind): what it is`:

  ```
  supplier
  total (number): with tax
  due_date (date)
  paid (yes or no)
  ```

  A kind is text (when none is said), number, whole number, date or yes or no. Take a table's fields, under them, writes those of a table there is and makes it the
  card's target. Check the rows opens them to be corrected: click a source's name to see the text, and the picture it
  was read from, under its row (a PDF opens in a tab). Then choose a table, or a new one, as the target and send it. A row keeps its id, so one
  corrected and sent again replaces itself. What could be read two ways is left empty and
  said: 1,200 and 1.200 are a thousand apart from one country to another, and a date is taken only as YYYY-MM-DD. For photos and scans, read the text in them first (OCR, each on its own),
  then take the fields out of those cards. A model that thinks before it answers is slow at this and may run out
  of tokens first: turn that off in its model server entry (for llama.cpp and vLLM,
  `"extra": {"chat_template_kwargs": {"enable_thinking": false}}`).
- **Target.** Each card's Target is the bucket or table it goes to. A card has none until you give it one:
  nothing is sent to a place you did not choose. A file without one says Not stored, as it is only in your browser until
  it is sent. Dropping a file on a bucket's or a table's page, or its
  Upload files, is choosing it. For the others one may be suggested, with a question mark beside the Target: a bucket
  whose name fits the kind of file, or a table whose fields fit the rows' columns. Press it to take it. At the top, "3
  without a target" opens what is suggested for them all, and sets one target for all of them. Select several cards (drag a
  box round them, or ⌘ click) to do the same for those. New bucket… asks for the workspace and the name.
- **Send.** The button at the top sends every card that has a target and is not sent yet; a card a step is still making
  is left out until it is made. Beside it, What sending does
  lists the workflows whose Table read node reads a target bucket: tick one and it starts once the files are in.
- **Notes** are for you: no step reads them and they are not sent.
- **The chat** sees the cards' names, targets and texts, not the files themselves. Ask it about them, or ask it to do
  something: each thing it proposes waits for Accept. A model that sees (vision-language) answers, but proposes nothing.

A file whose bytes are in its bucket already, or a second copy of one on the desk, is marked. A JPEG photo whose EXIF says
where it was taken (shown in its panel) goes up without it, unless you untick Leave out where photos were taken. Click a
file's name in the panel to rename it; with several selected, rename them by a pattern, such as `{date} trip {n}` (the
day a photo was taken, else the day the file last changed, and its number), each keeping its extension; files from a
dropped folder can be named by it (`{folder}/{name}`). Fields, in the same panels, give files going to a bucket fields
of their own; Label them by their folder sets `label` to the folder each was in (`pets/cats/tom.jpg` is a cat).

A desk is named by when it was made: the pencil beside its name, over the board or in the list, renames it.
It is saved as you work and kept until you delete it. The service keeps its cards, texts and targets; the files
themselves stay in the browser you dropped them in until they are sent. Open the desk in another browser and a
file not sent yet shows as a card without its content: drop the same file there again and the card has it back. A file
sent to a bucket is read back from the bucket. A desk open in two tabs or browsers is saved by one of them: the other says it was changed elsewhere, and you open that one
or keep this one. A desk holds up to 1,000 cards. Nothing expires a desk, and deleting one leaves what was sent where it is.
Closing a desk stops what it is sending; what was not sent yet is still on it.

### A bucket's remote: its files copied outside the service

A *remote* is a place outside the service that a bucket's files are copied
to: S3, and what speaks its API (Cloudflare R2, Backblaze B2, MinIO), B2's
own API, Google Cloud Storage, Azure Blob, or a folder (a mounted disk, say).
The service talks to it through [OpenDAL](https://opendal.apache.org): a
remote is OpenDAL's `scheme` with its `options`. A key, a password or a
token is never sent to the API: `secrets` names, for each such option, the
environment variable of the service that holds it. Set those in the
service's `.env` file (or its environment) and restart it; their values are
read when the remote is used, never stored, shown or logged, and jobs and
model servers do not get them. An option in `options` whose name looks like
a secret's (`key`, `secret`, `password`, `token`, `credential` or
`connection_string` in it), or whose value is a URL with a password in it
(`https://user:password@host`), is refused with `400`.

```bash
# In the service's .env (or its environment), then a restart:
#   R2_ACCESS_KEY_ID=...
#   R2_SECRET_ACCESS_KEY=...

# A remote on R2 (admin key): OpenDAL's s3 service at R2's endpoint, its keys by name
curl -X PUT localhost:8000/remotes/r2 -H 'Content-Type: application/json' -d '{
  "name": "r2", "scheme": "s3", "label": "Backups on R2",
  "options": {"bucket": "toolkit-files", "region": "auto",
              "endpoint": "https://<account id>.r2.cloudflarestorage.com"},
  "secrets": {"access_key_id": "R2_ACCESS_KEY_ID", "secret_access_key": "R2_SECRET_ACCESS_KEY"}}'
# -> {"name": "r2", ..., "buckets": [], "missing": []}   (missing: variables not set)

# Try it: a probe object under .toolkit-probe/ written, read back, listed and deleted
curl -X POST localhost:8000/remotes/r2/test
# -> {"name": "r2", "scheme": "s3", "steps": [{"step": "write", "ms": 182.4}, {"step": "read", ...}, ...]}
# or 503 {"detail": "The remote r2 could not write a probe object: PermissionDenied (permanent) at write ..."}

# Name it on a bucket: every file of it is copied there by a task queued now
curl -X PUT localhost:8000/db/default/scans/_remote -H 'Content-Type: application/json' -d '{"remote": "r2"}'

# Upload as before: a copy follows
curl -X POST 'localhost:8000/db/default/scans/_files?name=invoice-0043.pdf' \
  -H 'Content-Type: application/pdf' --data-binary @invoice-0043.pdf

# How the copy stands: files copied and waiting, and the latest copy (its error, if it failed)
curl localhost:8000/db/default/scans/_remote
# -> {"remote": "r2", "count": 2, "copied": 2, "waiting": 0,
#     "task": {"status": "succeeded", "result": {"remote": "r2", "copied": 2, "deleted": 0, "skipped": 0}, ...}}

# Each file's row says when it was copied; the files still waiting have no copied
curl 'localhost:8000/db/default/scans?copied=null'
```

On Backblaze B2 through its S3 API the remote is the same with
`"endpoint": "https://s3.<region>.backblazeb2.com"` and `"region":
"<region>"` (the region in the bucket's endpoint, `us-west-004` say), and its
application key as the secrets: `{"access_key_id": "B2_KEY_ID",
"secret_access_key": "B2_APPLICATION_KEY"}`. A folder is
`{"scheme": "fs", "options": {"root": "/mnt/backup/toolkit"}}`, outside
`DATA_DIR/files`: a root that is that folder, in it or above it is refused (`400`),
since the copies would be written over the files they copy.

| Endpoint | Body | Response |
|---|---|---|
| `GET /remotes` (admin) | | `{remotes}`: each spec, the buckets that name it, and `missing`, the variables its secrets name that are not set |
| `GET /remotes/{name}` (admin) | | the remote, as listed |
| `PUT /remotes/{name}` (admin) | `{name, scheme, options?, secrets?, label?}` | the remote; `400` for a secret in `options`, or a folder over `DATA_DIR/files`; `409` to change where its copies are while a bucket names it |
| `DELETE /remotes/{name}` (admin) | | `204`; `409` while a bucket names it |
| `POST /remotes/{name}/test` (admin) | | `{name, scheme, steps}`; `503` with the remote's error, or a variable not set |
| `GET /db/{ws}/{bucket}/_remote` (admin) | | `{remote, count, copied, waiting, missing, task}` (`missing`: the waiting files with no bytes on disk, once a copy skipped some) |
| `PUT /db/{ws}/{bucket}/_remote` (admin) | `{remote}` | the same; `null` names none; the one it names already: copy now what is behind; `404` for no such remote |

Each file goes to `<workspace>/<bucket>/<file id>` under the remote's
`root` (its bucket's top without one). A copy is a task of the kind `copy`,
one for a bucket at a time (a change while it runs queues one more, which waits for it):
it is queued after each upload and each delete in a bucket with a remote,
when the bucket's remote is set, and when the service starts and then every
hour, for each bucket with files waiting whose bytes are on disk, or whose
last copy failed or was cancelled (a file whose bytes are missing is skipped,
and stays waiting). It
streams each file not yet copied from disk to the remote, in parts, and
marks it `copied`, then deletes there the copies of files deleted here. A
remote that fails (down, a wrong key, a variable not set) fails the copy
with its message, which `_remote` shows and the bucket's page too; it is
tried again after 1, 2, 4, 8 and 16 minutes, and uploads go on meanwhile:
the files wait, and are copied once the remote works, within the hour after
the last retry, or at once with **Copy now** on the bucket's page (a
`PUT .../_remote` naming the remote it names already), which also starts a
retry that waits. Saving the remote (a variable of its secrets changed) does
the same for the buckets that name it. Nothing already copied is copied
again.

What stays where:

- **A file deleted** here is deleted at the remote by the next copy, and
  nothing else there is: what the remote holds that the service does not
  know of (copies of files uploaded after the backup a restore put back)
  stays, so a restore never costs the remote its copies.
- **A bucket dropped**, or its workspace, deletes its files here and leaves
  their copies at the remote: delete them there (`<workspace>/<bucket>/`)
  if they should go. A new bucket of the same name and remote takes the
  folder over, beside what the dropped one left.
- **A remote changed** on a bucket (another one, or none) leaves the copies
  at the old one where they are; every file is copied again to the new one.
  While a bucket names a remote, the remote cannot be deleted, nor where
  its copies are changed (`409`: its scheme, its options, or the variable a
  root or a bucket is read from): make another and name it on the bucket.
  Its label, and the variables its secret options name, can change (a key
  rotated).
- **A copy stopped or failed in the middle of a file** deletes what it sent
  of it, and the next copy sends it whole. On S3, R2 and B2 an unfinished
  multipart upload may stay at the provider, not listed with the objects but
  stored, until it is aborted: give the bucket a lifecycle rule that aborts
  incomplete multipart uploads after a day or so.
- **A file missing from disk** (a disk replaced, a file removed by hand) is
  read back from the remote when its download is asked for, if it was
  copied: into its place, checked against its size and SHA-256, then
  answered as usual, a `Range` too (`503` when the remote fails or holds
  something else). One never copied stays a `404`.

### Graph tables: rows joined by edges

Tables are graph tables, whose rows are the graph's nodes, unless made
plain. That holds for a table made by
`POST /db/{ws}` (where `graph` defaults to `true`), by a client's first
write, or by a schema put before any row; only `graph: false` makes a plain
table, as do the service's own stores (evals, jobs and the like) for theirs.
A graph table's rows are read and written exactly like any other table's,
with the same filters, schemas and transactions, but they can also be
joined by **edges**. The kind is chosen when a table is created and cannot
change later: to link the rows of a plain table (one made with
`graph: false`, or before tables were graph tables), create a table and
copy them over. The same embedded database holds both kinds,
so a graph table and a plain one can sit side by side in one workspace, and a
row of either can hold a plain reference (such as another row's id) to the
other; only edges need graph tables at both ends.

An edge has a type, goes from one row to another (`table/id`, both in graph
tables of the same workspace) and carries properties of its own. One edge
of a type joins a given pair of rows, so storing it again replaces its
properties. Edge types appear on the first edge of their name, or empty
when an admin makes one (`POST /db/{ws}/_edges`), and are listed per
workspace; an edge type cannot share a table's name. Deleting a row deletes
its edges, and dropping a graph table or an edge type deletes the edges with
it. In the database, a workspace's edges, of every type, are rows of its
`_edges` table: `type`, `from_table`, `from_id`, `to_table`, `to_id` and
`props` (the edge's properties, as JSON), which SQL reads as any table.

```bash
# Ann, Bob and Acme, in tables that declare name, so SQL reads it as a column
curl -X POST localhost:8000/db -H 'Content-Type: application/json' -d '{"name": "crm"}'
curl -X POST localhost:8000/db/crm -H 'Content-Type: application/json' -d '{"name": "people", "fields": [{"name": "name", "type": "string"}]}'
curl -X POST localhost:8000/db/crm -H 'Content-Type: application/json' -d '{"name": "companies", "fields": [{"name": "name", "type": "string"}]}'
curl -X POST localhost:8000/db/crm/_transaction -H 'Content-Type: application/json' -d '{"puts": {
  "people": [{"id": "ann", "name": "Ann"}, {"id": "bob", "name": "Bob"}],
  "companies": [{"id": "acme", "name": "Acme"}]}}'

curl -X PUT localhost:8000/db/crm/_edges -H 'Content-Type: application/json' -d '{"edges": [
  {"type": "knows", "from": "people/ann", "to": "people/bob", "since": 2020},
  {"type": "works_at", "from": "people/ann", "to": "companies/acme", "role": "CTO"}]}'

# Ann's edges, the rows next to her, and everyone within two "knows" steps of her
curl 'localhost:8000/db/crm/people/ann/_edges'
curl 'localhost:8000/db/crm/people/ann/_neighbors?_type=works_at'
curl 'localhost:8000/db/crm/people/ann/_traverse?_type=knows&_depth=2'

# A read-only query: one SELECT, its tables named as above, its edges rows of _edges
curl localhost:8000/db/crm/_query -H 'Content-Type: application/json' -d '{
  "params": {"n": "Ann"},
  "query": "SELECT p.id, c.name FROM people p JOIN _edges e ON e.type = '\''works_at'\'' AND e.from_id = p.id JOIN companies c ON c.id = e.to_id WHERE p.name = $n"}'
```

| Endpoint | Body | Response |
|---|---|---|
| `GET /db/{ws}/_edges` | | `{edges: [{name, count, size_bytes, joins: [{from, to, count}]}]}`, the workspace's edge types with the pairs of tables their edges join, most edges first; it reads every edge, which `GET /db/{ws}` does not |
| `POST /db/{ws}/_edges` (admin) | `{name}` | `201` + the empty edge type; `409` if it exists or a table has its name |
| `PUT /db/{ws}/_edges` | `{edges: [{type, from, to, ...properties}]}` | `204`; stores them, all or none; `400` if an end is not a row of a graph table |
| `POST /db/{ws}/_edges/_delete` | `{edges: [{type, from, to}]}` | `204`; all or none; edges not there are ignored |
| `DELETE /db/{ws}/_edges/{type}` (admin) | | `204`; drops the edge type with its edges |
| `GET /db/{ws}/{table}/{id}/_edges` | | `{edges, next?}`: the row's edges, `_type` (repeatable), `_direction` (`out`, `in`, `both`), `_limit`, `_cursor` |
| `GET /db/{ws}/{table}/{id}/_neighbors` | | `{neighbors: [{table, row, edge}], next?}`: the rows one edge away, same parameters |
| `GET /db/{ws}/{table}/{id}/_traverse` | | `{rows: [{table, depth, row}]}`: rows within `_depth` edges (1 to 10, default 2), nearest first, each once; `_type`, `_direction` (default `out`), `_limit` |
| `POST /db/{ws}/_query` (admin) | `{query, params?, limit?}` | `{rows}`: up to `limit` (≤ 1000) rows of one read-only SELECT; times in UTC, whatever the host's zone (below) |
| `GET /db/{ws}/_graph` | | `{nodes: [{table, row}], edges, tables, outside, more}`: the graph tables' first rows (`_table`, repeatable; all when none; `_limit` ≤ 5000 shared among them) and the edges of the `_type`s named (all when none; `_edge_limit` ≤ 20000) that join two of them; `outside` counts edges to rows not loaded, `more` says whether a limit cut the result |

**In the dashboard.** The Data section uses everyday words, as Access and
Notion do: tables, and **relationships** for edge types (their edges are
relationships too, as in Neo4j). The list on the left shows one workspace
at a time. Its name at the top opens the switcher, which finds a workspace
or a table by name (`app/peo` looks for tables like `peo` in workspaces like
`app`), lists the pinned tables first and folds the service's own data
away under **The service's own** (browsable but read-only). Each workspace
there shows how many tables, buckets and relationships it has, by their
icons; hovering the counts lists them by name, each a link to its page. The
**+** beside the switcher makes a workspace. Under it come the workspace's
pages, **Overview**, **Query** and **Diagram**, then its **Tables** (an icon
marks one with a vector field), **Buckets**, its tables of files,
**Relationships** and **Views**
([below](#views-and-dashboards-saved-reads-a-client-runs)), each with a
**+** that makes one: a table, empty or from a sample; a bucket; a
relationship; a view or a dashboard. A kept table is browsable but
read-only too, marked on the Overview with a lock and what keeps it. The
Overview shows the workspace's label, which the pencil beside it changes,
and lists its tables, buckets, relationships and views; a plain table, which
relationships cannot join, is marked so. A bucket's page lists its files
(name, size, type, when, the start of its hash, when it was copied to the
remote) and uploads, downloads and deletes them; several files can be picked
to upload at once. Above them, its remote is picked among the remotes (or
none), with how many files are copied and waiting, how the last copy
went, and **Copy now** while it is behind. The **Remotes** tab of Settings (`/admin#/remotes`) makes and edits the
remotes, in a form started blank or from a preset (R2, B2, S3, a folder),
their secrets named as variables, and tests one with a button.
A table's schema offers the `vector` type with its options, the model picked
among the embedding models the service lists (or any other ID typed in),
`from` among the table's string fields, and its two prompts (empty when made:
the model's own). A table with a vector field has a search box above its
rows: a text its model embeds (a vector, as JSON, without a model), how many
rows, words for its full-text fields, a **Hybrid** switch when it has them,
and a rerank model; the rows found are listed with their distance, and the
score of a hybrid or reranked search. A table's page
has its rows filtered by field = value and sorted as the list route does
(any other condition is the **Query** page's: **Open in query** in the table's ⋯ menu); a graph table's
row opens with its relationships listed, each linked to its type and to the row at the other
end. A relationship's page lists its edges (from, to and their properties)
filtered by a condition on its columns (`from_id = 'ann'`,
`props->>'since' >= '2020'`), and names the tables it joins
(`people → companies`). The graph itself is drawn in one place, the
**Query** page in its **Graph** mode; the table, relationship and row pages each open it at
what they show.

**Querying graph data.** The quick reads above cover most needs: a row's
edges, its neighbors with the edge each is reached by, and a breadth-first
traversal that reports how far each row is. For anything else, `_query`
takes a query over plain and graph tables alike; the dashboard's Data
section has a **Query** page per workspace in two modes, **SQL** over every table
and **Graph**, whose relationships (rows of `_edges`) are drawn, each
with its own draft, example queries, the workspace's names a click away, and the result as
a grid to export as JSON or CSV.

**Seeing the graph.** The Data section's **Query** page, in its **Graph** mode, draws the
relationships a query returns (rows of `_edges`, or any with `from_table`,
`from_id`, `to_table` and `to_id`), and before a query runs, a
sample of the graph tables' rows and the edges among them, with sigma.js,
each table in its own color.
`GET /db/{ws}/_graph` loads a sample (the first rows of each table, the
limit shared among them); double-clicking a row loads its neighbors
(`_neighbors`), so a graph is explored outward from where it matters. The
filters run in the browser, as in Neo4j Browser and Bloom: the legend
switches tables and edge types off; rules on a field (`age ≥ 30`,
`tags contains lead`, `email missing`, on any table or one of them; the
`degree` and `table` of a row count as fields) gray out the rows that fail
them, or hide them; a search highlights the rows whose values contain it;
and isolated rows can be dropped. Rows are labeled by a field of your choice
(`name` or `title` when most rows have one), sized by degree or all alike,
and the view exports as JSON. `_query` takes one
[DuckDB SELECT](https://duckdb.org/docs/sql/query_syntax/select) (a
`WITH ... SELECT` among them): the workspace's tables by their names (the
workspace is the schema a bare name is read in; quote one SQL keeps, such as
`"order"`), their declared fields as columns and the others through
`_rest` (`_rest->>'kind'`), and the edges as rows of `_edges`: a row's
neighbors are a join, a walk of several steps a `WITH RECURSIVE` (the
dashboard's examples show both). Pass values through `params`, as
`$name`. Rows come back as DuckDB gives them: a table's `_rest` as an
object, `_seq` (the number of the write that last changed the row) among
the columns. Anything but one SELECT is refused with `400`, saying why (a
`WITH` whose part inserts, updates or deletes as it runs, in a read-only
transaction), and DuckDB reads no file there. Times are read in UTC
whatever the host's zone, here as in a view's SQL and a workflow's SQL node:
`now()`, `date_trunc`, `hour()`, a date cast from a time and a time written
without a zone are UTC's. For a local time, `t AT TIME ZONE 'Europe/Berlin'`
of a time with a zone (`now()`, `to_timestamp(...)`) gives it; of one without,
it goes the other way, reading `t` as Berlin's. `_query` needs the admin key: names resolve within the workspace, but SQL can name any schema (`evals.datasets`,
`main.tk_audit`), so it can read everything the service stores; clients use
the reads above instead.

### Views and dashboards: saved reads a client runs

A **view** is a read of a workspace's data saved under a name, with
parameters and a display: SQL as `_query` takes it, a table's rows as its
list gives them, or a table's nearest rows as `_search` finds them, drawn as
a table, a number, a line, bar or pie chart, a graph or a bucket's files. The
admin writes views; a client key runs them, so a view is how the admin
chooses what a client may read without handing it `_query`. A key held to
some tables by its grants runs a workspace's views with `read` on
`shop._views`, or only those it names (`view:<name>`), and reads none of
their tables; `read` on the whole workspace (`shop.*`) runs them too. A **dashboard**
lays a workspace's views out on a page, sharing their parameters and
refreshing them together. Both are kept beside the workspace and go when it
is dropped.

Say the `shop` workspace holds orders:

```bash
ADMIN=admin-key; CLIENT=client-key
curl -X POST localhost:8000/db -H "X-API-Key: $ADMIN" -H 'Content-Type: application/json' -d '{"name": "shop"}'
curl -X PUT localhost:8000/db/shop/orders/_schema -H "X-API-Key: $ADMIN" -H 'Content-Type: application/json' -d '{"fields": [
  {"name": "region", "type": "string"}, {"name": "year", "type": "integer"}, {"name": "total", "type": "integer"}]}'
curl -X PUT localhost:8000/db/shop/orders/_bulk -H "X-API-Key: $CLIENT" -H 'Content-Type: application/json' -d '{"rows": [
  {"id": "o1", "region": "north", "year": 2025, "total": 120},
  {"id": "o2", "region": "south", "year": 2025, "total": 80},
  {"id": "o3", "region": "north", "year": 2026, "total": 95}]}'
```

A view of sales by region for a year, drawn as a bar chart. `params` is a
JSON Schema of an object: here one integer, `year`, that defaults to 2025.
The SQL takes it as `$year`, bound as a value, never written into the text:

```bash
curl -X PUT localhost:8000/db/shop/_views/sales_by_region -H "X-API-Key: $ADMIN" \
  -H 'Content-Type: application/json' -d '{
  "name": "sales_by_region", "label": "Sales by region",
  "source": {"kind": "sql",
             "query": "SELECT region, sum(total) AS total FROM orders WHERE year = $year GROUP BY region ORDER BY region"},
  "params": {"type": "object", "properties": {"year": {"type": "integer", "default": 2025}}},
  "display": {"type": "bar", "x": "region", "y": ["total"]}}'
```

Saving checks the SQL with DuckDB's own parser: one `SELECT`, so it changes
nothing, with no `$name` the params leave out; anything else is refused
(`400`, saying why). A `WITH` whose part writes reads as a `SELECT` to the
parser: it is saved, and each run is refused. The SQL reads a table's declared fields as columns (here
`orders` declares `region`, `year` and `total`); an undeclared one is
`_rest->>'name'`. A client runs the view with its key:

```bash
curl -X POST localhost:8000/db/shop/_views/sales_by_region -H "X-API-Key: $CLIENT" \
  -H 'Content-Type: application/json' -d '{"params": {"year": 2026}}'
# {"rows": [{"region": "north", "total": 95}], "columns": ["region", "total"],
#  "truncated": false, "ran_at": 1793718048.9, "cached": false}
```

A parameter the view does not declare, a required one left out or one of
the wrong type is refused (`400`, naming it), and a missing one takes its
default. Each run of a SQL view is held to a time limit, `VIEW_TIME_LIMIT_MS`
(its source's `time_limit_ms` may ask for less), past which its query is stopped, so no
text in the SQL gets past it: a view that takes longer is stopped and answers
`503`. It reads at most `VIEW_MAX_ROWS` rows (`max_rows` may ask for fewer);
`truncated` says when that cut them. Its answer is kept for the view's
`refresh_s` (30 s unless it says otherwise; 0 for never, else 5 at least) for
runs with the same parameters: those within it get the kept answer
(`cached: true`), so a dashboard open on many screens asks the database once
per interval. A run stopped at the time limit is kept too: the runs within
`refresh_s` after it answer `503` at once, with `Retry-After`, so a slow view
is not asked again and again. Saving the view again, or deleting it, drops
what was kept.

The other sources take the bodies their routes take, and a value written
`{"$param": "name"}` anywhere in them takes that parameter's value; one with
no value (not given, no default) is left out, so a filter applies only when
its parameter is given:

```bash
curl -X PUT localhost:8000/db/shop/_views/latest -H "X-API-Key: $ADMIN" -H 'Content-Type: application/json' -d '{
  "name": "latest", "label": "Latest orders",
  "source": {"kind": "rows", "table": "orders", "filters": {"region": {"$param": "region"}}, "sort": "-id", "limit": 20},
  "params": {"type": "object", "properties": {"region": {"type": "string", "enum": ["north", "south"]}}},
  "display": {"type": "table"}}'
```

A dashboard of the two, the chart two thirds of the page's width, sharing
`year` and `region` (each view takes the ones it declares), refreshed every
30 seconds (0 for never; 5 at least):

```bash
curl -X PUT localhost:8000/db/shop/_dashboards/sales -H "X-API-Key: $ADMIN" -H 'Content-Type: application/json' -d '{
  "name": "sales", "title": "Sales", "refresh_s": 30,
  "params": {"type": "object", "properties": {"year": {"type": "integer", "default": 2025},
                                              "region": {"type": "string", "enum": ["north", "south"]}}},
  "items": [{"view": "sales_by_region", "width": 8}, {"view": "latest", "width": 4}]}'
```

A dashboard is saved only when its views are the workspace's, and a view a
dashboard shows is not deleted (`409`, naming the dashboard). Reading a
view's or a dashboard's spec (`GET /db/{ws}/_views/{name}`) and every write
need the admin key; only running a view takes the client key.

**In the dashboard.** The Data section lists a workspace's dashboards and
views under **Views** in the list on the left, whose **+** makes a new view or a new
dashboard. A view's page has its parameters as a form at the top (their
values go in the address, so a link opens the same view with the same
values), its answer drawn, when it ran and whether it came from the cache,
and, behind **Edit**, its editor: the SQL in the query editor, or a rows or
search source as JSON, the params' JSON Schema, the display and its fields
(offered from the last answer's columns), its caps, **Preview** (which runs
what is typed and keeps nothing), **Save** and **Delete**. A chart reads as a
table too, and a display naming a field the answer lacks says so. A
dashboard's page has the shared parameters at the top, its views on a
12-column grid in order (one column on a phone), each refreshed at its
interval, and an editor for its title, parameters, refresh and views (add,
width, up, down, remove).

### Workflows: a table's rows through models, conditions and writes

A workflow takes the rows of one table through a graph of nodes and writes
what comes out. Each row is a JSON object: the table's row, and each node's
result under the node's id, so a later node reads an earlier one's by a
JMESPath on the row. Tag new tickets, move the spam out of `tickets` into
`trash` (written there, then deleted from `tickets`), and send the rest, with
their label, to another table; rows the classifier cannot do go to a third:

```bash
POST /workflows {"name": "Tag tickets", "page_size": 100, "trigger": {"interval_s": 3600},
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "support", "table": "tickets", "only_new": true}},
    {"id": "B", "type": "task", "settings": {"task": "text-classification", "model": "distilbert-base-uncased-finetuned-sst-2-english",
                                             "inputs": {"text": "body"}}},
    {"id": "S", "type": "switch", "settings": {"cases": ["B.label == 'SPAM'"]}},
    {"id": "T", "type": "table.write", "settings": {"workspace": "support", "table": "trash"}},
    {"id": "D", "type": "table.delete", "settings": {"workspace": "support", "table": "tickets"}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "support", "table": "tagged",
                                                    "fields": {"text": "body", "label": "B.label", "score": "B.confidence"}}},
    {"id": "F", "type": "table.write", "settings": {"workspace": "support", "table": "failed", "fields": {"why": "_error.message"}}}],
  "edges": [{"source": "A", "target": "B"}, {"source": "B", "target": "S"}, {"source": "B", "output": "error", "target": "F"},
            {"source": "S", "output": "0", "target": "T"}, {"source": "T", "target": "D"},
            {"source": "S", "output": "default", "target": "K"}]}
POST /workflows/dry-run {"spec": {...}, "limit": 20}   # the first rows through it, nothing written or deleted
POST /workflows/{id}/run {}                              # 202 with the run (webhook_url: told when it ends)
GET  /workflows/runs/{run}                               # its status, rows along each edge, each node's counts
```

The node types, with each one's settings as a JSON Schema, are
`GET /workflows/nodes`: Table read, Task (any task of `GET /tasks`, its inputs
JMESPaths on the row), File, Split, Explode, Gather and Search (below), Enrich, IF (outputs `true` and `false`), Switch (a
case's number each, and `default`), Set (IF, Switch and Set also
`error`, below), Merge (puts back together the rows
of one source row that went different ways), SQL, Notify and Dataset add (below), Table write (merged
into the row of the same id: the fields it writes are set, the row's others
kept, its vector among them; a row with no such id is added; a row the table
refuses, a unique value taken or a field of another type, goes to its `error`
output while the others are written and go on along its `out`) and Table
delete (deletes from a table the row of each row's id, `id` unless its `id`
JMESPath says; the rows go on along its `out`, a row whose row was not there
too). Wired after a write's `out`, as `D` above, a delete takes out only the
rows written: a ticket `trash` refused stays in `tickets`. A delete a ref to
the row refuses (`restrict`) fails the node, and the page deletes none. A node with
several edges in gets the rows of all of them. An output with several edges
gives each a copy of its rows, so ways from it that meet again would bring a
node a row twice: such a workflow is refused, saying to put a Merge before
that node. A row made of a row counts as that row, so a row meeting its own
chunks (or rows a SQL made of it) is refused too. Ways that part at different
outputs (an IF's `true` and `false`) take different rows and may meet. A
Gather may get an item two ways, and puts it back into one by its id; a Table
write of every field (no `fields`) may get a row two ways, and writes it once
by its id, the later way's fields winning field by field. A Table write that
names its fields is refused like any other node: each way's row holds every
field it names, null where that way set none, which would be written over the
other way's value. A Table delete may get a row two ways, and deletes it once.
A write and a delete pass on each copy, so a node after them would get it
twice.

A Notify node tells the saved webhook endpoints (under Webhooks above) of
each new or changed row that reaches it: a `workflow.row` event whose data
is the `workflow`'s name, the `run`, the `node` and the `fields` it was given
(each a JMESPath on the row; their names are what a template reads,
`{data.fields.x}`). The endpoints it names hear it, each of which must name
`workflow.row` among its events or name none; naming none, every endpoint
that hears the event does, and `WEBHOOK_URLS`. So an endpoint's `body`
template shapes the message for its receiver.

It sends one message per version of a row: the message's `webhook-id` is
made from the workflow, the node, the row's id and its write number. A page
done again after a restart, a retry, or a later run that reads the row
unchanged sends it under the same id, which a receiver drops as seen; an
edited row is a new message. So a Notify is for new or changed rows, not a
reminder repeated about a row that stays as it is. After a SQL or a
page-mode Script node, whose rows may be made anew on each page, it needs a
`key` (a JMESPath on what makes a row one), and a key told once is not told
again.

The messages are queued once the page is done, so a page that fails at a
node sends none, but for a write into or a delete from the table read: that
goes last, and they go before it, since the page done again would not read
the rows it wrote or deleted. The webhooks send and retry them by their own
rules, after other deliveries: a receiver that is down does not hold up or
fail the run. A dry run and an invoke send nothing. A row whose fields are
more than 64 KiB as JSON goes to the node's `error` output. A run queues at
most 1,000 messages from a node (none counted when nobody hears the event): a
page that would pass that fails the node, sending none of it, since that many
is a graph letting through rows it was not meant to. Urgent tickets
into a Slack channel:

```bash
PUT /queue/webhooks/endpoints/slack-support  {"name": "slack-support", "events": ["workflow.row"],
      "url": "https://hooks.slack.com/services/T000/B000/XXXX",
      "body": {"text": "Urgent ticket {data.fields.ticket} from {data.fields.domain}: {data.fields.body}"}}
# the Tag tickets workflow above, plus an IF on its out and a Notify on the IF's true:
    {"id": "U", "type": "if", "settings": {"condition": "contains(body, 'urgent')"}},
    {"id": "N", "type": "notify", "settings": {"endpoints": ["slack-support"],
                                               "fields": {"ticket": "id", "domain": "domain", "body": "body"}}}
    {"source": "B", "target": "U"}, {"source": "U", "output": "true", "target": "N"}
# -> Slack gets {"text": "Urgent ticket 41 from acme.example: urgent: the export is down"}
```

A Dataset add node adds each row that reaches it to an eval dataset (under
Evals below) as an example: its `input` (each of the task's inputs a JMESPath
on the row), maybe its `reference`, and as its suggestion what a Task node
before it answered (`suggestion`: the node's id; its model is the one the
example came from), which the dataset's Label tab offers, the least confident
first. So the tickets the classifier was unsure of are labeled by hand, and
the model trained on them. An example's id is made from the workflow, the
table read, the node, the dataset and the row's `key` (`_row`, the row's id in
the table read, unless said; after a SQL or a page-mode Script node, whose
rows that keep no `_row` have only their place in the page, it must be said),
and one already there is not added again: a page done again after a restart,
or a later run reading the row again, adds none twice, and a label given
meanwhile stays. A row without an input the task needs, or with more than 64
KiB of input and suggestion, goes to its `error` output. A dry run and an
invoke add nothing. The tickets the classifier was unsure of, and those it
could not do, to a dataset named `unsure tickets`:

```bash
# the Tag tickets workflow above, plus an IF on its out, and a Dataset add on the IF's true and B's error:
    {"id": "L", "type": "if", "settings": {"condition": "B.confidence < `0.6`"}},
    {"id": "U", "type": "dataset.add", "settings": {"dataset": "unsure tickets", "input": {"text": "body"},
                                                    "suggestion": "B", "task": "text-classification"}}
    {"source": "B", "target": "L"}, {"source": "L", "output": "true", "target": "U"},
    {"source": "B", "output": "error", "target": "U"}
```

A SQL node runs one SELECT over the rows that reach it, as a table named
`rows` (each field a column; a node's result, being nested, is JSON), and the
tables of its workspace; the rows it gives go on in their place. So a page of
tagged tickets can be joined to the team that owns each domain, filtered and
reshaped in one node (a field a table does not declare is in its `_rest`):

```sql
SELECT r.id, r._row, r.B->>'label' AS label, o._rest->>'team' AS team
FROM rows r JOIN owners o ON o.id = r.domain
WHERE r.B->>'label' <> 'SPAM'
```

It reads, never writes, within 30 seconds and 10,000 rows a page. A row
keeps its place (for a Merge after, and in an invoke's answer) by keeping
`_row`; a row the SQL makes (a count, or one that leaves out `_row`) is one
of its own, keyed by its place in the page (`Q#0`), which the next page's
rows take again: write such rows, and the items a Split or an Explode makes
of them, by a field of their own, not by a key or an item id made from them.
It sees one page at a
time (`page_size`, at most 1,000 rows), so a count or a dedupe is of a page,
not of the whole table; a join reads the whole of the other table.
A File node reads the bucket file each row names (`file`, a JMESPath, `id` by
default, which is the file's when the rows are the bucket's own) and puts it
under the node's id: `content`, `name`, `content_type` and `size`. Its
`encoding` says what `content` is: `text` (an HTML or MHTML page's visible
text, a PDF's or a Word document's text, else the file as UTF-8), `base64` (the
audio speech-to-text takes), or `data_url` (an image for a vision-language
chat). A file that is gone, larger than `max_bytes` (10 MiB unless said, 25 MiB
at most: every row of a page holds its file at once) or not text goes to its
`error` output, as does a PDF or a Word document locked by a password, broken,
or longer than 2,000 pages or 10 million characters. A PDF's pages are apart
by a blank line, a Word document's paragraphs a line each; a scanned PDF,
pictures of its pages, has no text to give. So the recordings
uploaded to a bucket are transcribed into a table, a page of files at a time:

```bash
POST /workflows {"name": "Transcribe calls", "page_size": 10, "trigger": {"interval_s": 600},
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "calls", "table": "recordings", "only_new": true}},
    {"id": "F", "type": "file", "settings": {"workspace": "calls", "bucket": "recordings", "encoding": "base64"}},
    {"id": "S", "type": "task", "settings": {"task": "speech-to-text", "model": "openai/whisper-small",
                                             "inputs": {"audio": "F.content", "filename": "name"}}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "calls", "table": "transcripts",
                                                    "fields": {"file": "id", "name": "name", "text": "S.text"}}}],
  "edges": [{"source": "A", "target": "F"}, {"source": "F", "target": "S"}, {"source": "S", "target": "K"}]}
```

An image reaches a vision-language model as a chat whose `image_url` is the
data URL: `"inputs": {"text": "'Describe it'", "messages": "[{role: 'user',
content: [{type: 'text', text: 'Describe it'}, {type: 'image_url', image_url:
{url: F.content}}]}]"}`. An invokable workflow with a File node reads its
bucket's files for whoever invokes it, by the ids they send.

A Table write the File node's rows reach with their content (by any way from
its `out` output but a Split of `F.content`, whose chunks leave it out) names
the fields it writes: with none it would write every field, the content among
them, so the workflow is refused. A field named writes what its JMESPath
gives, so `F` or `@` still writes the content.

A Split node cuts a text (`text`, the field that holds it, or one within one:
`F.text`) into chunks of at most `size` characters (1,000 unless said), each a
row of its own: the row's fields but that text, and under the node's id the chunk's `id` (the row's key, the node's
id and its place: `d1#S#0`, its `_row` too), `parent` (the row's key), `index`, `of` (how many chunks the text gave),
`start` (where in the text it starts) and `text`. A chunk
ends in its second half, at the last paragraph's end there, else a sentence's,
else a space (`boundary`: `paragraph`, `sentence` or `word`), and the next
repeats the `overlap`'s words before it (100 characters unless said, less than
half the size). A text that is empty, not a text, or gives more than
`max_chunks` (1,000 unless said) goes to the `error` output; a page whose
texts give more than 10,000 chunks fails the node, so a workflow of long
documents takes a small `page_size`. Since a chunk is a row of its own, a Merge
does not put a text's chunks back together (a Gather does, below), and an invoke answers them after
the rows it was given, each tied to its row by `S.parent`. A Table write of the chunks takes its id from them
(`S.id`): written by their row's id, or any other id chunks share, all but the first go the write's
`error` way, since each would be written over the one before. Written by
`S.id`, a text split again writes its chunks in place; one that got shorter
keeps its old last chunks. The id holds the node's id, so a Split deleted and
added again under another id writes its chunks beside the old ones.

An Explode node makes each item of a list (`list`, the field that holds it, or
one within one) a row of its own, as a Split does a text's chunks: the row's
fields but that list (so each item carries its row's other fields: explode a
row whose other fields are small), and under the node's id the item's `id`
(the row's key, the node's id and its place: `i1#E#0`, its `_row` too),
`parent` (the row's key; in an invoke, its place among the rows sent: 0, 1,
...), the `item`, its `index` and `of` (how many the list
held). A list that is empty, not a list, or longer than `max_items` (1,000
unless said) goes to the `error` output. A Gather node puts them back: for
each row the items of the Explode (or Split) it names (`explode`) were made
of, by their `parent`, one row, its first item's fields but the Explode's
result (and an error), and under the node's id `items`, what its `fields`
(JMESPaths) say of each item, in the list's order, `got` (how many came) and
`of`. An item a node failed takes that node's `error` way, so `got` is less
than `of` unless that way leads to the Gather too; a row none of whose items
came gives none, and a row that is no item of the Explode goes to the Gather's
`error` way. The items of a row all go through one page, so a Gather sees them
together, after a SQL node too as long as it keeps the Explode's column. An
item may be exploded (or split) again, and gathered back a level at a time:
a Gather of the outer level over inner items not gathered yet fails, saying to
gather the inner ones first.
So each line of an invoice is classified, and the invoice written
with its lines' labels:

```bash
POST /workflows {"name": "Label invoice lines",
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "shop", "table": "invoices"}},
    {"id": "E", "type": "explode", "settings": {"list": "lines"}},
    {"id": "C", "type": "task", "settings": {"task": "text-classification", "model": "distilbert-base-uncased-finetuned-sst-2-english",
                                             "inputs": {"text": "E.item.description"}}},
    {"id": "G", "type": "gather", "settings": {"explode": "E", "fields": {"line": "E.index", "label": "C.label"}}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "shop", "table": "labelled",
                                                    "fields": {"labels": "G.items", "complete": "G.got == G.of"}}},
    {"id": "F", "type": "table.write", "settings": {"workspace": "shop", "table": "failed", "id": "_row",
                                                    "fields": {"why": "_error.message"}}}],
  "edges": [{"source": "A", "target": "E"}, {"source": "E", "target": "C"}, {"source": "C", "target": "G"},
            {"source": "G", "target": "K"}, {"source": "E", "output": "error", "target": "F"},
            {"source": "C", "output": "error", "target": "F"}]}
```

Items keep their row's `id`, so a Table write of them by it (or by any id
they share) would write each over the one before: it sends all but the first
its `error` way, and writes them by their own (`E.id`, or `_row` as `F` here,
which takes the explode's failed rows too) when told.

A Search node finds, for each row, the `k` rows (5 unless said) of a table
with a vector field nearest the row's `text` (a JMESPath), as the table's
`_search` does: the field's model embeds the text, as many at once as the
model takes. `filters` holds each field the rows found must hold a value of,
from a JMESPath on the row (`"lang": "lang"` for a row's own language,
`"lang": "'en'"` for the same on every row), compared as the row holds it: a
text `"2024"` is no number 2024 (`to_number(year)` makes one); `hybrid` ranks by the text's words
too, `rerank` names a reranker that reads four times `k` rows found and keeps
the `k` it scores best, and `fields` the fields of each row found to give (and
its id; none: every one but its vector). Under the node's id go its `results`,
nearest first, each `{row, distance}` (and `score` with `hybrid` or a
reranker); a row without a text goes to the `error` output.

So PDFs uploaded to a bucket become chunks a table embeds as it writes them,
and each question asked in another table gets its three nearest chunks, read
again by a reranker, and an answer a question-answering model finds in them:

```bash
POST /db/kb {"name": "chunks", "fields": [
  {"name": "text", "type": "string", "fulltext": true}, {"name": "doc", "type": "string", "indexed": true},
  {"name": "embedding", "type": "vector", "model": "ibm-granite/granite-embedding-small-english-r2", "from": "text"}]}
POST /workflows {"name": "Chunk documents", "page_size": 5, "trigger": {"interval_s": 600},
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "kb", "table": "docs", "only_new": true}},
    {"id": "F", "type": "file", "settings": {"workspace": "kb", "bucket": "docs"}},
    {"id": "S", "type": "split", "settings": {"text": "F.content", "size": 1000, "overlap": 100}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "kb", "table": "chunks", "id": "S.id",
                                                    "fields": {"doc": "id", "name": "name", "text": "S.text"}}},
    {"id": "E", "type": "table.write", "settings": {"workspace": "kb", "table": "unread", "fields": {"why": "_error.message"}}}],
  "edges": [{"source": "A", "target": "F"}, {"source": "F", "target": "S"}, {"source": "S", "target": "K"},
            {"source": "F", "output": "error", "target": "E"}, {"source": "S", "output": "error", "target": "E"}]}
POST /workflows {"name": "Answer questions", "page_size": 50, "trigger": {"interval_s": 60},
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "kb", "table": "questions", "only_new": true}},
    {"id": "Q", "type": "search", "settings": {"workspace": "kb", "table": "chunks", "text": "question", "k": 3,
                                               "rerank": "BAAI/bge-reranker-v2-m3", "fields": ["doc", "text"]}},
    {"id": "R", "type": "task", "settings": {"task": "question-answering", "model": "deepset/tinyroberta-squad2",
                                             "inputs": {"question": "question", "context": "join(' ', Q.results[*].row.text)"}}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "kb", "table": "answers",
                                                    "fields": {"question": "question", "answer": "R.answer",
                                                               "docs": "Q.results[*].row.doc"}}}],
  "edges": [{"source": "A", "target": "Q"}, {"source": "Q", "target": "R"}, {"source": "R", "target": "K"}]}
```

Here the bucket `docs` of the workspace `kb` is the first workflow's table:
its rows are its files, each `id` the file's. A file that is not text or a PDF
that is locked, and a scanned PDF, which has no text to split, go to `unread`
with why.

Saving checks the graph: one Table read, no cycle, every node reached, every
JMESPath and the functions it calls (`lower(x)` is refused: JMESPath has no
`lower`), each task known, given every input it needs and its model in
`ALLOWED_MODELS`, and each node's result read only after it and by the fields
it has (`B.lable` of a classifier is refused, saying it gives `label`,
`confidence`, `scores`). A workflow that reads only new rows (`only_new`)
cannot write into its own table: each run would read back what the last one
wrote. A node's panel in the editor lists what it can read.

To tag a table in place, read it with `filters` instead: a /db list's
filters (`"label": null`, `"score:lt": 0.5`, `"lang:in": ["en", "de"]`), all of
which must hold, applied in the table's own query. So each run reads only the
rows with no label yet, and the rows it labels never come back:

```bash
POST /workflows {"name": "Label tickets", "trigger": {"interval_s": 3600},
  "nodes": [
    {"id": "A", "type": "table.read", "settings": {"workspace": "support", "table": "tickets", "filters": {"label": null}}},
    {"id": "B", "type": "task", "settings": {"task": "text-classification", "model": "distilbert-base-uncased-finetuned-sst-2-english",
                                             "inputs": {"text": "body"}}},
    {"id": "K", "type": "table.write", "settings": {"workspace": "support", "table": "tickets", "fields": {"label": "B.label"}}},
    {"id": "F", "type": "table.write", "settings": {"workspace": "support", "table": "tickets", "fields": {"label": "'FAILED'"}}}],
  "edges": [{"source": "A", "target": "B"}, {"source": "B", "target": "K"}, {"source": "B", "output": "error", "target": "F"}]}
```

A row the Task fails would else keep no label and be tried by every run: `F`
marks it. A dry run reads by the filters too; an invoke takes the rows it is
given. With `only_new`, a changed filter takes only the rows written after: the
rows read before are not read again, so a filter widened later misses them
until `POST /workflows/{id}/reset`.

#### Scripts in workflows

A Script node runs Python you write on each page of rows: a polars transform,
a parser, a rule too long for a JMESPath. It is off until the operator sets
`WORKFLOW_SCRIPTS=true` and restarts, and it imports what a job environment
holds, `scripts` by default (polars), installed once by the setup-env job
with `{"name": "scripts"}` (or `scripts/setup_job_env.sh scripts`). The code
defines `run(rows)` with a plain `def`, or `run(rows, params)` to get the
node's `params` (a JSON object, `{}` by default) with each page, so one piece
of code serves several nodes; only a parameter named `params` gets them. In `map` mode, the default, it gets the fields the node names
(`fields`; none: every field not starting with `_`) and gives one result per
row, in order, which goes under the node's id as a Task's does. A node
`L` with `"fields": ["body"]` and this code gives each row `L.words` and
`L.shouting`:

```python
import polars as pl


def run(rows):
    df = pl.DataFrame(rows)
    return df.select(
        words=pl.col("body").str.split(" ").list.len(),
        shouting=pl.col("body") == pl.col("body").str.to_uppercase(),
    )
```

`run` may give a list or, as here, a polars DataFrame. In `page` mode the
rows it gives go on in place of the page's, as a SQL node's do (a row keeps its
place by keeping `_row`). A row the code could not do goes to the node's
`error` output, as a Task's does, with `_error` saying why: in `map` mode its
result is `{"_error": "why"}`, that key alone; in `page` mode it is a row
carrying `_error`. An `_error` that is null or empty is no error (a
DataFrame's column of them). With nothing on that output the run fails.

The code may ask a model with `ask(task, model, inputs)`, for one of the
models the node names in `models` (none by default) that `ALLOWED_MODELS`
allows: the service sends each input as a request, as many at once as the
model takes, and gives back a list with each input's result, or
`{"error": "why"}` for one that failed. Ask once for the page's inputs, not
once a row, so they share batches. A node `R` with `"models":
["facebook/bart-large-mnli"]` sends a model only the rows its rule cannot
settle:

```python
def run(rows):
    hard = [r for r in rows if "refund" not in r["body"]]
    answers = iter(ask("zero-shot-classification", "facebook/bart-large-mnli",
                       [{"text": r["body"], "labels": ["billing", "bug", "other"]} for r in hard]))
    return ["billing" if "refund" in r["body"] else next(answers).get("label", "other") for r in rows]
```

A page's asks send at most four inputs a row (an input is one request, even
one that carries many texts; an ask counts one at least, a refused or empty
one too) and 16 MB in all; an ask past those, or of a model not in `models`,
raises a `RuntimeError` in the code, which it may catch. The time the models take is not the page's `timeout_s`.
A model with no room, or one that does not load, ends the page and the run is
tried again later, as for a Task node; a model taken out of `ALLOWED_MODELS`
fails the run. An invoke's asks are the workflow's: its models, not the
calling key's. `ask` is for `run`'s own thread: one it starts may not call it.

One process runs the code of every Script node of an environment for a whole
run, a dry run or an invoke: it starts at the first page any of them gets, in
about half a second with polars, and ends with the run, so what the code keeps
in a global lasts the run and no longer. Each node's code is loaded at its
first page, in a namespace of its own, so one node's globals are not
another's; but the nodes share the process's folder and working directory,
its log, its imported modules, and one can reach the other's objects: they
are the same admin's code in the same run. An
exception fails the run, naming the node and the line of its code; so does a
load or a page that takes longer than its node's `timeout_s` (60), whose
process is stopped (the process's start counts against the node whose first
page started it).

So that an invoke does not pay that start, the service keeps spares:
`SCRIPT_SPARES` (1) processes per environment a run used in the last 10
minutes, started and sandboxed, waiting for their first code with the modules
already imported that the code run there imports first (its import lines at
the top, before any other line). Code that must set something before a module
is imported (an environment variable such as `POLARS_MAX_THREADS`) sets it
before its first import: a module another node of the environment imports at
its top may otherwise be imported already. A run takes one and a new one
starts in the background: an invoke's process is then ready in a few ms, not
0.2 to 0.8 s (measured with polars: about 200 ms a call without, 6 ms with).
Each spare costs about 67 MB while it waits and serves one run only, ended
with it, so nothing a script keeps reaches the next. A spare, even one still
starting, holds one of `SCRIPT_PROCESSES`' places and gives it up to a run
that finds none free; with more environments in use than free places, some
have no spare. One started before its environment was set up again is ended
unused. Set `SCRIPT_SPARES=0` for none.

The process is sandboxed before it reads the code (nono: Seatbelt on macOS,
Landlock on Linux). It may read its environment's Python and packages and a
folder of its own (the process's, which the run's nodes share), which it may
also write and which goes with the process, and nothing else; it has no
network, not even this host. On macOS it can
start no program and reach no system service, the clipboard included; on Linux
a program it starts is held the same way as the script. It gets none of the
service's environment, so no key. Where the sandbox cannot be applied (no
`nono-py` in the environment, a Linux kernel without Landlock) the node answers
503 and the code never runs. A file it writes stops at 1 GB, the log of its
prints too (past that, a print fails), but the sandbox does not bound memory
or CPU: `SCRIPT_PROCESSES`
(4) caps the processes at once, and on macOS nothing else bounds what they
use. Each environment a workflow's Script nodes name holds one for the whole
run, so a workflow with more environments than that is refused. The process is ended with its whole process
group when the run ends, but on Linux a
script that starts a session of its own (setsid) can leave a process behind,
still sandboxed, that the cap no longer counts. Scripts' folders are
`DATA_DIR/.scripts`, never under `/var/folders` on macOS, where its sandbox lets
DNS through (the node answers 503 there). On Linux the sandbox depends on the
kernel's Landlock (its network rules from 6.7, signals from 6.12), and has not
been tested there yet.

A *custom node* is a Script node saved by name, so it is written once and
placed in many workflows: the Custom nodes tab of Workflows, or `PUT
/workflows/custom-nodes/{name}`. It is a Script node's settings with a name,
a label and a description for the palette, and `params`, the JSON Schema of
what a workflow's node of it is given, which the editor draws as its form.
Saving it is checked as a Script node is (scripts on, the code's `run`, the
models in `ALLOWED_MODELS`). This one tags tickets with labels a workflow
picks:

```sh
curl -X PUT localhost:8000/workflows/custom-nodes/tag -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'content-type: application/json' -d '{
  "name": "tag", "label": "Tag", "description": "Each ticket under one of the labels given",
  "fields": ["body"], "models": ["facebook/bart-large-mnli"],
  "params": {"type": "object", "required": ["labels"],
             "properties": {"labels": {"type": "array", "items": {"type": "string"}, "minItems": 2}}},
  "code": "def run(rows, params):\n    answers = ask(\"zero-shot-classification\", \"facebook/bart-large-mnli\", [{\"text\": r[\"body\"], \"labels\": params[\"labels\"]} for r in rows])\n    return [a.get(\"label\") or {\"_error\": a[\"error\"]} for a in answers]"
}'
```

A workflow's node of it is `{"id": "T", "type": "custom", "settings": {"node":
"tag", "params": {"labels": ["billing", "bug", "other"]}}}`; its params are
checked against the schema, with its defaults filled in, when the workflow is
saved. When a workflow is saved or a run starts, each custom node becomes the
Script node it stands for, with the code saved then, so the Script node's
checks cover it and a run keeps that code, beside its spec, in `resolved`
(`GET /workflows/runs/{id}`): a run that resumes goes on with the code it
started with, and an edit of the custom node changes later runs only. An edit
whose params schema no longer takes the params a workflow gives it is refused,
and so is deleting a custom node a workflow uses (409, naming the workflows).

A run reads its table a page at a time, oldest write first, up to the newest
write when it started, and takes each page through the graph in memory. A
Task node sends each row as its own request, as many at once as the model
takes, so the rows share batches and a row that fails fails alone, to the
node's `error` output with `_error` saying why. With nothing on that output
the run fails, after the pages it finished. A model with no room, or one that
does not load, is no row's fault: the run stops after the pages it finished
and is tried again later, a minute on, then two, then four. Those are three
failures in a row: a try that finishes a page starts the count again, so a
rate limit that lets some pages through does not end a long run. An
expression a row's values do not fit in an IF, a Switch or a Set (`length(x)`
where `x` is null) fails that row alone, to the node's `error` output, as a
Task's does: else, with `only_new`, every later run would stop at the same
row. In a Table write's id or fields it is the node's fault: the run fails at
once, naming the node, as a try again would meet the same row. The run's
requests are low priority: a client's request for the same model goes first.
After each page the run stores how far it read, so a run the service stopped
under goes on from there. A page cut short is done again whole: a Table write into the table
read, or a Table delete from it, goes last in its page, so a row marked there
as done, or gone from there, was done. Only the nodes after its `error`
output, which takes the rows it did not write or delete, may follow it: a
node after its `out` is refused, as the page done again would not have the
rows written (past what the run reads) or deleted, so do that work before it.
A Table delete whose rows the table read refers to, by a ref that is
`on_delete: unset` (the rows unset take a new write number) or `cascade` (of
another table than the one read), is refused too. A row
written while a run reads, an edit too, is left for the next
run. With `only_new`, each run reads only the rows written since the last one,
which counts as far as the pages it finished even when it failed or was
cancelled, and a trigger queues no run while nothing new was written;
`POST /workflows/{id}/reset` reads the whole table again, as does a change of
the table read, and a run under way when either is made does not undo it.
Runs of a workflow never overlap: one may wait while one runs, and asking for
another while one waits gives that one; when that one waits for its retry
(a busy model stopped it), it starts now, from the start, with the workflow as
saved now. A trigger runs it on a cron
expression or every `interval_s` seconds, as a job's schedule does.

A saved workflow can also be a call: `POST /workflows/{id}/invoke` takes up to
100 rows in place of its table's, all at once, and answers each, in order,
with every node's result it got. It writes and deletes nothing (Table write
nodes count what they would write), so it takes the client key: several
models and a branch as one request. Only a workflow saved with `"invokable": true` takes
one (403 otherwise), since its SQL nodes read as the admin, the service's own
tables among them. With the workflow above, made invokable:

```bash
POST /workflows/{id}/invoke {"rows": [{"body": "spam offer"}, {"body": "lovely"}]}
{"rows": [{"body": "spam offer", "B": {"label": "SPAM", "confidence": 0.98, ...}},
          {"body": "lovely", "B": {"label": "POSITIVE", "confidence": 0.99, ...}}],
 "edges": [...], "nodes": {...}}
```

A row a node failed carries `_error`; the others go on. An error nobody
expected (a model's own) is named there by its type only, as in any answer of
the service, unless `DEBUG` is on; its text is in the log. Its requests go
before the low-priority ones of runs, as someone waits for them.

Each row a run writes says which run wrote it, in `_run` (a Table write's
`stamp: false` leaves it out, as one into a strict table that does not
declare `_run` must); a row it deletes leaves only its run's counts (a Table
delete's `deleted`, the rows that were there), so write it elsewhere first, as
the move above does, to keep it.
`GET /workflows/runs/{run}` has what made it:
the spec as it ran, and in the counts of each Task node (and Script node that
asks) the `revisions`, by model, the Hub commits of the weights that answered
(usually one). So a label in a table
can be traced to the model, and the version of it, that gave it:

```bash
GET /db/support/tagged/1        # {"id": "1", "label": "SPAM", "_run": "86527dd6dc504a75"}
GET /workflows/runs/86527dd6dc504a75
# {"spec": {...}, "nodes": {"B": {"rows_in": 100, ..., "revisions": {"org/spam-classifier": ["989aa79..."]}}}, ...}
```

The dashboard's **Workflows** section (`/admin#/workflows`) draws a workflow
on a canvas: add nodes from the palette, join an output to a node's input,
and click a node for a form of its settings. **Dry run** takes the first rows
through what is drawn, saved or not, labels each edge with the rows that went
along it and shows the rows as they left the node you click; a run picked in
the runs list shows its counts the same way.

## Enrichers: look values up in outside services

`POST /enrich {"value": "8.8.8.8"}` tells you what outside services know about
a value: its type is detected (IPv4, IPv6, CIDR, AS number, domain, URL, email,
phone, MD5/SHA-1/SHA-256, CVE, crypto wallet, or generic text), every enricher
that takes that type runs at once, and the reply holds each one's result and
the outputs merged. Like Maltego transforms, but each enricher is a small
definition, not code: an HTTP request with `{value}` (and `{secret}`, the API
key, and `{type}`) filled in, and `outputs` that pick fields from the JSON reply
with [JMESPath](https://jmespath.org) expressions.

```json
{
  "name": "abuseipdb",
  "inputs": ["ipv4", "ipv6"],
  "terms": "non_commercial",
  "secret": "ABUSEIPDB_KEY",
  "ttl": "24h",
  "rate_limit": "1000/day",
  "request": {
    "method": "GET",
    "url": "https://api.abuseipdb.com/api/v2/check",
    "query": {"ipAddress": "{value}", "maxAgeInDays": "90"},
    "headers": {"Key": "{secret}"}
  },
  "outputs": {"score": "data.abuseConfidenceScore", "reports": "data.totalReports", "is_tor": "data.isTor"}
}
```

The dashboard's **Enrichers** section (`/admin#/enrichers`) lists them, looks
any value up, and edits them: a form for the request and outputs, a test
button that shows the request sent (key masked) and the mapped result, and a
field that saves the API key, encrypted (see API keys below). Your own enrichers, and your
changes to the built-in ones, are kept in the database; deleting a changed
built-in restores it as shipped. Reverse DNS (`ptr`) is a
request too: the `reverse_ptr` value filter turns the address into its
`in-addr.arpa` name for a DNS-over-HTTPS query.

What runs: an enricher needs to be enabled, its terms must be in
`ENRICHER_TERMS`, and its key must be set unless it is marked optional. Each
result says why it did not run otherwise (`no_key`, `disabled`, `not_allowed`,
`rate_limited`). Results are cached per value for the enricher's `ttl`
(`refresh: true` skips the cache), its `rate_limit` is enforced before a
request goes out, and a 429 from the source pauses it. Requests go to public
addresses only (`ENRICH_ALLOW_PRIVATE=true` lifts that), since the templates
are editable. The source's raw reply is kept with the result and served to
the toolkit's own clients only.

Built in: ipwho.is, ipapi.is, IPinfo Lite, AbuseIPDB, Shodan InternetDB,
RIPEstat (network, abuse contacts, AS), RDAP for IPs and domains, DNS over
HTTPS (A, AAAA, MX, NS, TXT), crt.sh, URLhaus, ThreatFox, MalwareBazaar, CIRCL
hashlookup, CVE Services, EPSS, NVD, Blockstream Esplora (Bitcoin), Gravatar,
LeakCheck public, GLEIF, and reverse DNS. Each carries its `terms` (`open`,
`attribution`, `non_commercial` or `paid`) as published by the source in
October 2026: VirusTotal-style free tiers that forbid commercial use are
marked `non_commercial`, so a commercial deployment sets
`ENRICHER_TERMS=open,attribution,paid` and adds the paid ones it subscribes to.

## Traces and evals: debug requests, benchmark models

Every request leaves a trace: its input and output, kept `TRACE_RETENTION_DAYS` days (default 3; those older are deleted hourly) in the database beside its request's model, task, timing and outcome, which are kept `MONITORING_RETENTION_DAYS` (a trace never longer than its request). The admin's Activity & logs section lists the requests of any time range; click one for its input and output, or search the words in them (`GET /admin/requests?q=...`). Long strings are cut and media is kept as its size and hash only. Tag requests with an `X-Trace-Tag` header (comma-separated) and group them with `X-Session-Id` to find them again; the playground tags its own. Each request also says where it came from (`source`): `api` for an app's (a client key), `admin` for the admin key's (the playground, the admin's pages), `data` for a table's vectors and searches, `workflow` and `eval` for their runs; the Overview's router counts them so. A request a client key sent names the key (`key_id`, and `GET /admin/requests?key_id=3f2a9c1e` lists that key's), a workflow it invokes too, and each request says how many inputs its model worked through (`inputs`: an embedding's texts, a reranker's documents,
a batch's inputs). Set `TRACE_RETENTION_DAYS=0` to keep no traces at all (those kept before are dropped too).

Feedback closes the loop from what clients see to what you label. While traces are kept, the reply of every model route (`/inference`, `/v1/...`) names its trace in an `X-Trace-Id` header (a batch's, its first input's; a page's script can read it, since CORS exposes it). The app that sent the request posts what its user made of the answer: a `score` from 0 (wrong) to 1 (right), a `correction` (the output it should have had, in the task's output shape: a label, a text), a `comment`, or any of them. Feedback replaces what the trace had, and goes when the trace does. A client key reaches only its own requests' traces. Activity & logs filters requests by it (good, bad, corrected), and the trace dialog shows it and lets the admin give their own. A trace copied into a dataset takes its feedback as the example's reference: its correction, or, when it scored at least 0.5, the output it got; one with a bad score and no correction is left to label.

```bash
# /inference also gives it in its body as trace_id; /v1 replies only in the header
TRACE=$(curl -s -D - -o /dev/null localhost:8000/inference -H "Authorization: Bearer $CLIENT_KEY" -H 'Content-Type: application/json' \
  -d '{"model_id": "support-intent", "task": "text-classification", "input": {"text": "refund please"}}' \
  | awk 'tolower($1) == "x-trace-id:" {print $2}' | tr -d '\r')
curl -X POST localhost:8000/traces/$TRACE/feedback -H "Authorization: Bearer $CLIENT_KEY" -H 'Content-Type: application/json' \
  -d '{"score": 0, "correction": "billing", "comment": "it is about a charge"}'
# the corrected ones, then into a dataset, labeled already
curl "localhost:8000/admin/requests?feedback=corrected&since=$(( $(date +%s) - 7 * 86400 ))" -H "X-API-Key: $ADMIN_API_KEY"
curl -X POST localhost:8000/admin/datasets/$DATASET/examples -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"trace_ids": ["'$TRACE'"]}'
```

To compare models, save traces (or add examples by hand, or import JSON Lines) to a dataset in the Evals section, then run any model the service can load over it. A run sends its examples as many at once as the model takes: 32 to a classifier, which answers them in one forward pass instead of 32 (about nine times cheaper per text), as many as a model server runs at once, and one at a time to a model that answers one at a time, so a live request never waits behind a pile of the run's. An example is kept as given, so a run sends the model exactly that; a trace whose input was cut cannot become one. A run the service stopped under resumes by itself when it is back; one that failed or was cancelled resumes where it stopped when you ask. Score the outputs with metrics that need no model (exact match, contains, valid JSON; word error rate for transcripts; MRR and nDCG@10 for rerank outputs, whose reference lists the relevant documents' indexes, `[0, 3]`; entity F1 for token classification, per example), or let an LLM judge score them against a rubric or pick the better of two runs' answers (asked in both orders, so position bias cancels). Scoring runs on [Pydantic Evals](https://pydantic.dev/docs/ai/evals/): the judge is any chat model the service serves, asked through its own `/v1`: one it runs, or one on another server (Ollama, vLLM, a provider) through a model server entry, so its key stays in the key store; it answers with a structured verdict, is retried while its endpoint fails, and an output it could not grade is marked so, not the whole run. A run of a classifier (text or zero-shot classification) also shows its classification report over the examples with a reference, with nothing to start: accuracy, macro F1, each label's precision, recall and F1, and the confusion matrix. A run of a token classifier shows its entity report in the same way: precision, recall and F1 over every entity of the examples (micro), and each label's, an entity right only when its label, start and end all are. Two runs compare example by example. Everything is also reachable as JSON under `/admin/datasets` and `/admin/runs` (see [STRUCTURE.md](../STRUCTURE.md)).

A run can say on its own whether a model is good enough: give it a threshold (**Pass if** in the run form). When it ends, it is scored by that metric (accuracy and macro F1 come from its classification report, `entity_micro_f1` from its entity report), and the run keeps `passed` and `measured`, which its `run.finished` webhook carries too. It is measured as the run's report or summary is, over the examples with a reference. A run with a failed example never passes; for word error rate the value is the most it may be. A run that failed or was cancelled has no verdict (`passed` is null) until it is resumed and ends.

```bash
curl -X POST localhost:8000/admin/runs -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"dataset_id": "'$DATASET'", "model_id": "trained:3f2a9c1e", "task": "text-classification",
       "threshold": {"metric": "accuracy", "value": 0.9}, "webhook_url": "https://example.com/hook"}'
# when it ends: {"passed": false, "measured": 0.87, ...}
```

To watch a model over time, schedule its runs (**Repeat** in the run form): a new run of the dataset on a cron expression or every so many minutes, hours or days, each checked against the threshold and told to the webhook. A schedule keeps the newest `keep_last` of its runs that ended (100 unless it says; `null` keeps every one), the older deleted as one ends, and the dataset's Schedules list shows whether its last run passed. Deleting the dataset deletes its schedules. A schedule whose model has left `ALLOWED_MODELS` makes no run, and says so in the log.

```bash
curl -X POST localhost:8000/admin/evals/schedules -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"dataset_id": "'$DATASET'", "model_id": "trained:3f2a9c1e", "task": "text-classification", "name": "nightly",
       "threshold": {"metric": "accuracy", "value": 0.9}, "cron": "0 3 * * *", "webhook_url": "https://example.com/hook"}'
curl "localhost:8000/admin/evals/schedules?dataset_id=$DATASET" -H "X-API-Key: $ADMIN_API_KEY"
curl -X DELETE localhost:8000/admin/evals/schedules/$SCHEDULE -H "X-API-Key: $ADMIN_API_KEY"
```

To label examples, give the dataset its labels (`positive, negative, neutral`) in its Label tab: it shows the examples without a reference one at a time, the least confident suggestion first. The suggestion is what the model a trace came from answered, or the answers of a run you pick, so a zero-shot or older classifier run over unlabeled examples pre-labels them, and the ones it was least sure of come first. Press a label's number, Enter to take the suggestion, or S to pass over one. Without labels you type each reference, starting from the suggestion: a corrected transcript, an answer. Any reference can be changed or taken away later from the Examples tab; a run's classification report follows at once, but its metric scores stay as they were scored until you score it again.

When a bigger model labels well enough, take its labels in bulk rather than one by one: run it over the dataset, pick that run under Suggestions from, set the least confidence to take (0.9, say), and press Accept suggestions. Every example still to label whose suggestion is a label (one of the choices, when there are some) or a text's entities, at least that sure, gets it as its reference; the rest stay in the queue for you. The same through the API:

```bash
curl -X PATCH localhost:8000/admin/datasets/$DATASET -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"labels": ["positive", "negative"]}'
curl "localhost:8000/admin/datasets/$DATASET/to-label?run_id=$RUN&limit=20" -H "X-API-Key: $ADMIN_API_KEY"
curl -X PATCH localhost:8000/admin/datasets/$DATASET/examples/$EXAMPLE -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"reference": "positive"}'
curl -X POST localhost:8000/admin/datasets/$DATASET/to-label/accept -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"run_id": "'$RUN'", "min_confidence": 0.9, "split": "train"}'
# {"accepted": 318}
```

To measure a model on examples it did not learn from, hold some out: set the dataset's Test share (in its Label tab) to 20% (`test_share: 0.2` through the API; half at most), and a fifth of its examples are its test side, each by a hash of its id, so an example keeps its side and one added later takes its own. The training file then takes the train side only, and a run answers the test side unless you pick the train side or all. Accepting a model's labels for the train side only (`"split": "train"`) keeps the test side's references your own.

```bash
curl -X PATCH localhost:8000/admin/datasets/$DATASET -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' -d '{"test_share": 0.2}'
# ... "examples": 520, "test_share": 0.2, "test_examples": 108 ...
```

To train a classifier on the labeled examples, press the dataset's Train button: it writes them as the training file of the `text-classifier` job and submits it with the params you pick (the base model, epochs, learning rate). The job fine-tunes the encoder, scores each epoch on a held-out share of each label, keeps the best, and its result names the model, `trained:<job id>`, served for `text-classification` like any classifier ([jobs/README.md](../src/jobs/README.md)). Then measure it: a run of `trained:<job id>` over the dataset's test side (or another dataset; over a dataset without a split it scores examples it learned from) shows the classification report, and a run of the classifier you had before over the same examples compares with it.

```bash
curl -X POST localhost:8000/admin/datasets/$DATASET/training-file -H "X-API-Key: $ADMIN_API_KEY"
# {"path": "evals/<dataset id>.jsonl", "rows": 412, "labels": {"negative": 198, "positive": 214}, "job": "text-classifier"}
curl -X POST localhost:8000/jobs -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"job": "text-classifier", "params": {"train_file": "evals/'$DATASET'.jsonl", "epochs": 3}}'
```

Each training gives a new model ID, but what names a classifier (a workflow's Task node, a vector field, a client key's
models, `ALLOWED_MODELS`) should not change with every retrain. So serve it under a name of your own: a
[model server](#model-servers) entry that is another name for the trained model (`same`). Under the job in the Jobs section,
type a name and press Serve as; or PUT the entry. When the next training is better, point the same name at it: the old
model unloads once its requests finish, and the next request loads the new one under the name everything already holds.

```bash
curl -X PUT localhost:8000/admin/model-servers/models/support-intent -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"task": "text-classification", "same": "trained:3f2a9c1e"}'
curl -X POST localhost:8000/inference -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"model_id": "support-intent", "task": "text-classification", "input": {"text": "my card was charged twice"}}'
# ... "model_used": "trained:3f2a9c1e:text-classification" ...
# Retrained as job 7b01d4aa and it measured better: the same PUT with "same": "trained:7b01d4aa".
```

Entities go round the same loop. Save traces of a token classifier (or add texts with `"task": "token-classification"`) to a dataset; its Label tab then shows each text with the entities the model found marked in it. Select text and press a label's number (or type a new label) to mark an entity, take one away with its ×, and press Enter to save: an empty list is a label too, for a text with none. A reference is the task's own output shape, so a trace's output is one as it is. Train, and the Train button offers an entity tagger, the `token-classifier` job; its model is `trained:<job id>` for `token-classification`. Then measure it:

```bash
curl -X PATCH localhost:8000/admin/datasets/$DATASET/examples/$EXAMPLE -H "X-API-Key: $ADMIN_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"reference": {"entities": [{"label": "PER", "text": "Ada Lovelace", "start": 0, "end": 12}]}}'
curl -X POST "localhost:8000/admin/datasets/$DATASET/training-file?task=token-classification" -H "X-API-Key: $ADMIN_API_KEY"
# {"path": "evals/<dataset id>.entities.jsonl", "rows": 230, "labels": {"LOC": 141, "PER": 388}, "job": "token-classifier"}
curl -X POST localhost:8000/jobs -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"job": "token-classifier", "params": {"train_file": "evals/'$DATASET'.entities.jsonl", "base_model": "dslim/distilbert-NER"}}'
curl -X POST localhost:8000/admin/runs -H "X-API-Key: $ADMIN_API_KEY" -H 'Content-Type: application/json' \
  -d '{"dataset_id": "'$HELD_OUT'", "model_id": "trained:'$JOB'", "task": "token-classification",
       "threshold": {"metric": "entity_micro_f1", "value": 0.85}}'
# when it ends: {"entities": {"count": 50, "precision": 0.91, "recall": 0.86, "f1": 0.88, "labels": [...]}, "passed": true, ...}
```

## Model servers

Generative models are best served by a tool built for them. A model ID can
be forwarded to a server you already run (Ollama, LM Studio, vLLM on another
box), started here on demand (MLX on Apple Silicon with `mlx_vlm.server` or
`mlx_lm.server`, vLLM on CUDA, `llama-server` for GGUF), or run in this
process. Each model names one of those, its backend. List them in
`model_servers.toml` (copy
[model_servers.example.toml](../model_servers.example.toml)), or add them in
the Model servers tab of the admin's Settings:

```toml
[providers.ollama]
url = "http://127.0.0.1:11434"
on_evict = "unload"   # free Ollama's memory when this cache evicts the model

[models."qwen3.5-4b"]
task = "vision-language"
provider = "ollama"
upstream_model = "qwen3.5:4b"

[models."qwen3.5-4b-mlx"]
task = "vision-language"
cmd = "mlx_vlm.server --model mlx-community/Qwen3.5-4B-4bit --host 127.0.0.1 --port {port}"
upstream_model = "mlx-community/Qwen3.5-4B-4bit"
memory_gb = 3.5
```

When `qwen3.5-4b` loads, its backend is checked first: Ollama must answer.
If it does not, the request is a 503 saying so (`nothing answers at
http://127.0.0.1:11434`), and an eval run or a workflow stops there rather
than send every row on to fail. One that answers without listing
`qwen3.5:4b` is tried all the same, with a warning in the log. A started
server, such as `qwen3.5-4b-mlx`'s, must be installed; one that then fails to
start fails the load (a 503; the log says why).
If Ollama stops answering later, the model is dropped and the request tried
once more, which loads it again: answered if Ollama is back, a 503 if not.
When a server answers a request 401, 403 or 404 (it refuses the key, or has
no `qwen3.5:4b`), that request is a 503 saying what the server answered, and
nothing else is ended, as such a refusal may be that request's own. A server
that answers 408, 429, 502, 503 or 504 (a rate limit, a model still loading)
is busy: that request too is a 503, with the server's `Retry-After`. Any other
refusal, a field of `extra` the server does not take say, is that request's
400. Each response names the backend that answered (`backend`,
`toolkit.backend` in `/v1` replies), and so does its trace.

The cache treats a model server like any other model: it counts `memory_gb`
against `MAX_MEMORY_GB` (a server elsewhere counts 0 unless it says), evicts
it when idle and room is needed, and stops a started server's process, which
frees all of its memory. If the process dies (a Metal abort, an
out-of-memory kill) only that model fails, and the next request starts it
again. On CUDA, `on_evict = "sleep"` uses vLLM's sleep mode, so an evicted
model wakes in seconds instead of reloading.

**Engines.** A program you start the same way for many models is set up once
in the file, as an engine, and each model names it and fills in its fields.
The example file sets up llama.cpp, MLX LM, MLX VLM and vLLM:

```toml
[engines."llama.cpp"]
cmd = ["llama-server", "--model", "{model}", ["--mmproj", "{mmproj}"], "--ctx-size", "{ctx}",
       "--parallel", "{parallel}", "--kv-unified", "--host", "127.0.0.1", "--port", "{port}"]
health_path = "/health"
fields.model = { type = "path", under = "~/models", description = "The .gguf file" }
fields.mmproj = { type = "path", under = "~/models", optional = true }
fields.ctx = { type = "int", default = 8192, min = 512 }
fields.parallel = { type = "int", default = 1, min = 1, max = 64, sets = "max_concurrency" }

[models."PaddlePaddle/PaddleOCR-VL-1.8"]
task = "vision-language"
engine = "llama.cpp"
args = { model = "~/models/paddleocr-vl-1.8-gguf/PaddleOCR-VL-1.8-GGUF.gguf", mmproj = "~/models/paddleocr-vl-1.8-gguf/PaddleOCR-VL-1.8-GGUF-mmproj.gguf", ctx = 16384 }
```

`{model}` and the others are the fields; `{port}` is the free port. The
`--mmproj` pair is a group: left out when the model gives no `mmproj`.
`parallel` sets `max_concurrency` too, so this service sends the server as
many requests as it runs. Each value is one word of the command and can never
start with `-`, and a path must be inside its field's `under` folder, so the
admin key chooses values, never a program: the Model servers tab adds such a
model without `MODEL_SERVERS_ALLOW_COMMANDS`, with a form made from the
engine's fields. Only the file names engines. A model whose `memory_gb` is
unset is counted by the size of the weight files its command names (the
`.gguf` and its projector here), where a model on the Hub is counted by its
safetensors. Naming the entry after the Hub ID, as here, sends every request
for `PaddlePaddle/PaddleOCR-VL-1.8` to llama.cpp instead of running it in this
process: on an M1 Max that took a crop's OCR from 37-57 seconds to 5.

**Several names for one model.** A vision model that reads text, captions
images and answers questions about them need not run once per job. One entry
runs it; the others say `same = "<that entry>"` and give the `defaults` of
their own: input fields filled in when a request leaves them out.

```toml
[models."qwen3-vl-4b"]
task = "vision-language"
engine = "llama.cpp"
args = { model = "~/models/qwen3-vl-4b-gguf/Qwen3VL-4B-Instruct-Q4_K_M.gguf", mmproj = "~/models/qwen3-vl-4b-gguf/mmproj-Qwen3VL-4B-Instruct-F16.gguf", ctx = 16384, parallel = 2 }

[models."ocr"]
task = "vision-language"
same = "qwen3-vl-4b"
defaults = { text = "Read all the text in this image. Reply with the text only.", do_sample = false, max_length = 1024 }
```

```bash
curl -X POST localhost:8000/inference -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d '{"model_id": "ocr", "task": "vision-language", "input": {"image": "scan.png"}}'
```

`ocr` loads `qwen3-vl-4b`: one llama-server, counted once, one queue on the
Overview, whichever name a request uses. The reply's `model_used` is
`qwen3-vl-4b:vision-language`; the request log, its trace, `ALLOWED_MODELS`
and a client key's models keep `ocr`, so a key can be given `ocr` without
`qwen3-vl-4b`. A request's own fields win over the defaults, and a chat request
(`messages`) carries its own prompt; what a `/v1` request leaves out, such as
`max_tokens` or `temperature`, takes the defaults before the route's own
values. `same` may also name any model this
service runs, a Hub ID or `trained:<job id>`, as long as it serves the same
task; the named model is never another name itself, and a name sets nothing of
how the model runs (its memory, concurrency, timeouts): its entry does.
Unloading or pinning a name unloads or pins the model, for every name, and a
client key with `manage_models` given the name may do so. A saved entry other
names point at cannot be deleted until they point elsewhere. A `hub` entry
loads its own copy of the model, with its own settings: two names that should
share one load say `same`.

Each model server runs up to `max_concurrency` requests at once (default 8),
since those servers batch; in-process models run one at a time. Servers
given by `url` can be on other machines, which is how to spread models over
several GPUs or hosts behind this one gateway.

**Another toolkit.** One toolkit can be another's provider, for chat,
completions, embeddings, rerank and transcriptions (the five tasks a server
elsewhere answers; an entry for another task, a classifier, runs its model here). On the toolkit with the GPU, make a client key; on this one, add a
provider with that toolkit's URL and paste the key, then a model on it:

```toml
[providers.gpu-box]
url = "http://gpu-box:8000"

[models."qwen3:8b"]
task = "text-generation"
provider = "gpu-box"
```

This one sees that the server is a toolkit, from its model list and from the
`toolkit` field of each reply, and names the other's backend after its own:
`backend` is `gpu-box: qwen3:8b → ollama: qwen3:8b`, in the reply, the
request log and the trace (`→ in-process` when the other ran it itself).
The Overview's Queues card marks the model `⇄ gpu-box`; its queue there is
only what waits here, and the other toolkit's Overview shows its own.

**Editing in `/admin`.** The Model servers tab of Settings lists the entries with
the backend each runs on, edits providers (with presets for Ollama, LM
Studio, llama.cpp, MLX LM, Jan, LocalAI, vLLM and SGLang at their default
ports) and entries, and has a Test button that probes the entry as edited and says
whether a load would be refused, and why. Changes are saved to
`model_servers.json` in `DATA_DIR`, never to the TOML file. A saved entry replaces the file's of the same name until it is
reverted, and takes effect at once: a loaded model whose entry changed is
unloaded once its requests finish, and the requests that come meanwhile wait
for it (up to `MODEL_WAIT_TIMEOUT`), then load the new entry. Commands run on this host, so the
dashboard can keep the `cmd` and `env` the file gives a model but not add
new ones, unless `MODEL_SERVERS_ALLOW_COMMANDS=true`. A model on an engine
needs no such leave: pick the engine and fill in its fields.

**API keys.** To use a hosted service, pick it under Add hosted in the
Providers card (OpenAI, OpenRouter, Groq, Mistral, DeepSeek, Together,
Fireworks, xAI), paste its key and save. Then add a model on that provider,
with the service's own name for it as `upstream_model`. Any other
OpenAI-compatible server that asks for a key works the same way through
Other, with what comes before `/v1` as its URL.

The key is sent as a bearer token to that provider alone and never shown
again. A new key works from the next request, with no reload. To change a
provider's URL, remove its key first: it was given for the old one. A key set
in the environment instead goes with a provider in `MODEL_SERVERS_FILE`:
`/admin` will not make a new provider over a key that is already set. If a
provider refuses its key, the Test button says so.

Keys typed into `/admin` (providers and enrichers) are encrypted in
`DATA_DIR/secrets.json`, so a copied data folder or a backup gives none of them away.
The master key that opens them is kept elsewhere. On a desktop there is nothing
to set: the operating system's credential store keeps it. A container or a
headless server has none, so saving a key answers 503 until you set
`SECRETS_MASTER_KEY` in its real environment (`env.example` shows how to make
one). Lose the master key and you paste the keys in again. Encryption protects
copies of the files, not a running service, which needs the real keys to call
others.

An enricher names the variable that holds its key, and a remote the variables
of its secrets. Neither may name one of this service's settings, a provider's
key, or a variable the service's child processes get, but any other variable
in the service's environment they can, and their requests carry its value to
their own URLs: give the service only the keys an admin may use.

Jobs and the servers the service starts get only what a program needs of its
environment (paths, locale, proxies and certificates, the GPUs, the settings
of the ML runtimes and caches, the Hub token), never its settings or keys. A
server that needs more is given it in its entry's `env`.

**On a Mac, run the service natively, not in a container.** Containers on
macOS get no Metal GPU, so the Docker and Podman images run models on the
CPU there. MLX and MPS need host processes. A containerized service can
still forward to Ollama or LM Studio on the host at
`http://host.docker.internal:11434` (or `:1234`). In containers the file is
read from `/app/data/model_servers.toml` and edits are saved to
`/app/data/model_servers.json` (the data volume).

## Model memory

The cache budgets loaded models by their size, not by a process-wide figure.
Before a model loads, its size is estimated from its safetensors headers (no
download, nothing allocated), in the dtype it will load in, plus 20% for
inference. A started model server counts its `memory_gb`, or without one the
weight files its command names (else its upstream model's); one running
elsewhere counts nothing. A model with no estimate counts what loading actually took.
There is no limit on how many models are loaded, only on their memory.

A CUDA GPU has memory of its own, so beside one the models on it and the
models in RAM (AutoGluon predictors, rules) are counted apart: each memory has
the `MAX_MEMORY_GB` budget and its own free memory, and a load evicts only
models in its own. On a Mac the GPU shares the RAM, so there is one memory, as
on a machine without a GPU.

Room is made **before** loading: idle models are evicted, least recently used
first, until the new one fits `MAX_MEMORY_GB` and the memory actually free on
the device (other processes included). So the old and new
model are never loaded together, and only one model loads at a time. A model
with a request in progress is never evicted, and neither is a pinned one
(`PINNED_MODELS`, or `pin` when loading). Nor is a model evicted the moment
it goes idle: it keeps its place for `MODEL_KEEP_S` seconds (default 3), since
its client's next request is usually on the way, and two clients taking turns
would otherwise cost a load on every request. When no model can go, a load
waits up to `MODEL_WAIT_TIMEOUT` seconds, then answers 503 with `Retry-After`
set from the busy models' recent request times. The same limit holds once the
model is loaded: a request that would wait longer than `MODEL_WAIT_TIMEOUT` for
it, behind the requests ahead (for a slot, or for a batch), is answered 503 at
once with `Retry-After`, rather than queued.

**Priority.** A request says how urgent it is with `X-Priority: high`, `normal`
or `low`; without the header it is `high`, since someone is waiting for the
reply. The eval runner and the judge send `normal`; a workflow run, an import
of rows and a fill of a vector field ask at `low`, and a workflow's dry run and
invoke at the request's own priority. Send `low` for bulk work a script can
wait for. A waiting load takes a busy model's place when it
outranks that model's work: at once when its priority is higher, or after
`MODEL_TURN_S` seconds (default 15) when it is the same, so a model with steady
work cannot keep the room from another for ever. The busy model is drained:
its requests finish, new ones for it wait, and it is unloaded, then loaded
again when its turn comes. Running requests are never interrupted, and a
pinned model is never drained. Keep `MODEL_TURN_S` well above a model's load
time (each turn costs a load) and below `MODEL_WAIT_TIMEOUT`. `/models/status`
and `/admin` show each model's budgeted size, the device's real memory use,
what is free, and each model's queue and expected wait.

**Changing the budget.** The *Memory limits* card on `/admin` (or
`PUT /admin/config` with the admin key, body `{"values": {"MAX_MEMORY_GB": 6}}`)
changes `MAX_MEMORY_GB`: a lower budget unloads idle models straight away,
and models busy with a request stay until it finishes. The value is saved to
the settings file (`ENV_FILE`), so it lasts across restarts, and the change
shows in the dashboard's event feed. A real environment variable would win
over the file on restart, so while one sets it the change is refused (409);
the compose files therefore leave it empty unless the host sets it.

## Performance tips

1. **GPU Memory**: Set `MAX_MEMORY_GB` a little below what the GPU (or, on a Mac, the unified memory) can spare; beside a CUDA GPU, the RAM has the same budget
2. **Model Selection**: Use smaller models for faster loading (e.g., `LiquidAI/LFM2.5-230M` instead of `Qwen/Qwen2.5-0.5B-Instruct`)
3. **Generation Speed**: Serve chat and vision models through a model server: MLX on Apple Silicon, vLLM on CUDA. Both batch concurrent requests
4. **Model Preloading**: Load frequently used models at startup

## Troubleshooting

### Out of Memory Errors
- Reduce `MAX_MEMORY_GB`
- Set `memory_gb` for each model server, so the budget knows its size
- Use smaller models
- Ensure sufficient GPU memory

### 503 "every loaded model is busy"
- The memory is taken by models with requests in progress; raise `MAX_MEMORY_GB`, or retry after `Retry-After` (seconds, from the busy models' recent request times). `GET /models/status` shows `loads_pending` and each model's `queued` and `estimated_wait_ms`

### Model Loading Failures
- A load that fails answers 503, "`<model>` could not be loaded for `<task>`", naming the error by its type (its text
  too with `DEBUG`); its traceback is in the log. A workflow run, an eval run, an import or a vector fill it stopped
  is tried again later, going on from where it stopped; its three retries are counted again from each piece of work it
  keeps (a workflow's page, an import's batch, a run's answers, a fill's vectors)
- Check internet connection for model downloads
- Verify model IDs are correct
- Check available disk space

### Models run on the CPU beside an NVIDIA GPU
- On Linux the default install is torch's CPU build; startup then warns, and `DEFAULT_DEVICE=cuda` fails with
  "Torch not compiled with CUDA enabled"
- Install the CUDA build: `TORCH=cuda make up` for the container, `export UV_NO_GROUP=cpu` then `make install`
  for a local install, or `pip install -r requirements.cuda.txt` (see [Setup details](#setup-details))

### Performance Issues
- Monitor GPU memory usage
- Consider using CPU-only mode for smaller models
- Adjust cache settings based on usage patterns

### Podman Issues
- Ensure Podman is installed: `podman --version`
- For rootless mode, configure subuid/subgid: `podman system migrate`
- SELinux hosts: the `./data/images` bind mount carries the `Z` label; add it to any other bind mount you add

