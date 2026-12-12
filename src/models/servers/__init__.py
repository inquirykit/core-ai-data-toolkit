"""
Models served by OpenAI-compatible servers, each entry by its one backend.

Every model in MODEL_SERVERS_FILE, or saved from /admin (entries.py), names
its backend: a server that already runs (a ``url``, or a ``provider`` such as
Ollama or LM Studio), a server this service starts (a ``cmd``: mlx_vlm.server,
vllm serve, llama-server..., or an ``engine`` the file sets up once, filled in
per entry), a Hub model run in this process (``hub``), or another model it is a
name for (``same``). A
task the OpenAI API lacks (a classifier, token classification) takes a hub
backend: its entry is a stable name for a model run here, a classifier a job
trained (``trained:<job id>``) too.

When the model loads, ``ServerModel.resolve`` probes the backend, so a load
that cannot work is refused at once, as NoBackend (503) saying why:

- a url backend must answer its ``health_path``. One whose model list
  (``/v1/models``) does not list the model is tried all the same, with a
  warning in the log;
- a cmd backend's program must be installed;
- a hub backend needs a model file that serves its ID for the task;
- a name for another model, that model's backend (or model file).

What a slow probe found unavailable (a server that does not answer) is the
answer for the next few seconds (``UNANSWERED_S``), so the requests that
waited behind it get it at once, not a probe each.

A cmd server that fails to start, or a hub model that fails to load, fails
the load (LoadFailed). A server that stops answering marks the model dead: the
cache drops it, and the request is retried once, which loads the entry again
(and finds the server gone, or back). A server that answers a request 401, 403
or 404 (a key it refuses, a model it does not have) ends nothing, as the
refusal may be the request's own (a moderation 403): the request alone is
NoBackend (503), naming what the server answered, which stops an eval run or a
workflow's page rather than fail each row. So is one it answers 408, 429,
502, 503 or 504 (busy, or still loading), with the server's Retry-After. Any
other refusal (a 400) is the request's own. A load itself sends the server
nothing.

The cache holds what runs the backend, under the entry's ID: a ServerModel,
which talks to a server, or a hub backend's model itself. A name for another
model (``same``) has nothing of its own there: the manager asks for the model it names (``registry.runs_as``), so
every name of a model finds the one loaded, and the request keeps its name for
the allow-list, grants, its event and its trace. To the cache it is
like any other model: loaded on demand, counted against MAX_MEMORY_GB by the
entry's ``memory_gb`` (estimated from the weights for cmd and hub backends:
a cmd's from the weight files and folders its command names, else its upstream
model's on the Hub; none for a server elsewhere), evicted when idle. Stopping a started server
returns all of its memory, and a crash in it (a Metal abort, an out-of-memory
kill) takes down only that model.

Where the parts are:

- resolving an entry (the probe) and ServerModel: model.py;
- what MODEL_SERVERS_FILE and /admin say: entries.py;
- the entries in effect: registry.py;
- the servers this service starts: processes.py;
- the requests to a server (chat, completions, embeddings, rerank,
  transcriptions): openai_client.py.

The names the rest of the service uses are imported here, so ``models.servers``
is the one module to import.
"""

from .entries import (  # noqa: F401  (the names the rest of the service uses, through models.servers)
    MODEL_ID, PROVIDER_NAME, REMOTE_TASKS, Kind, ModelEntry, Provider, ServerSpec, ServerStore, draft, dump_entry,
    is_key_variable, key_variable, new_command, parse_specs, provider_key, tasks,
)
from .model import NoBackend, ServerModel, probe  # noqa: F401
from .processes import _free_port, _processes, _sleeping, stop_all  # noqa: F401
from .registry import (  # noqa: F401
    configured, load_configured, register_specs, reload, restored, serving, specs,
)
