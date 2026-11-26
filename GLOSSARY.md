# ai_toolkit

A self-hosted service for small models and the data work around them: tables, files, jobs, evals and the pages that
drive them. This is the language the code and the docs use for it.

## Language

**Data file**:
A file of rows whose columns are named once, by its header line or by its objects' keys: a CSV, TSV, JSON Lines, JSON
array or Parquet file that someone imports into a table or trains a model on.
_Avoid_: dataset (an eval's examples), CSV (for every format), table (a /db table)
