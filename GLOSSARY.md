# ai_toolkit

A self-hosted service for small models and the data work around them: tables, files, jobs, evals and the pages that
drive them. This is the language the code and the docs use for it.

## Language

**Data file**:
A file of rows whose columns are named once, by its header line or by its objects' keys: a CSV, TSV, JSON Lines, JSON
array or Parquet file that someone imports into a table or trains a model on.
_Avoid_: dataset (an eval's examples), CSV (for every format), table (a /db table)

**Model server entry**:
A model ID the operator maps to a task and to backends, tried in order when it loads: the ID clients ask for a model
by, whether a server elsewhere, a server this service starts or a model run here answers it.
_Avoid_: server model (an entry's model may run here)

**Backend**:
One way a model server entry can be answered: a server that already runs, one this service starts, or a model run in
this process. One is chosen when the entry loads, and it answers until the entry is unloaded.
_Avoid_: provider (a server several backends name), server (for a model run here)

**Cadence**:
When a schedule runs: on a cron expression, or every so many seconds, never both. A job's schedule, a workflow's
trigger, an eval's repeated runs and the backups each have one.
_Avoid_: interval (one kind of cadence), trigger (for any schedule but a workflow's)
