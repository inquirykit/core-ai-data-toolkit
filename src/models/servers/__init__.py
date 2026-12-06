"""
Models served by OpenAI-compatible servers, each with backends tried in order.

Every model in MODEL_SERVERS_FILE, or saved from /admin (entries.py), names one
or more backends: a server that already runs (a ``url``, or a ``provider`` such
as Ollama or LM Studio), a server this service starts (a ``cmd``:
mlx_vlm.server, vllm serve, llama-server...), or a Hub model run in this
process (``hub``), the last resort. A task the OpenAI API lacks (a classifier,
token classification) takes hub backends only: its entry is a stable name for
a model run here, a classifier a job trained (``trained:<job id>``) too.

The backend is chosen when the model loads, not per request: the cache needs
the model's size before loading it, and that depends on the backend, and a
reply cannot switch servers halfway. Resolving the entry (``ServerModel.resolve``)
probes every backend, and the first that can serve the model wins until the
model is unloaded:

- a url backend must answer its ``health_path`` and, when that is a model list
  (``/v1/models``), list the model. One that answers without listing it is used
  only when no other backend can serve the model;
- a cmd backend's program must be installed;
- a hub backend needs a model file that serves its ID for the task.

A cmd server that fails to start, or a hub model that fails to load, is
skipped for ``FAILED_COOLDOWN`` seconds, and the load moves on to the next
backend (``TryNextBackend``; the manager resolves the entry again). A url
server that stops answering marks the model dead: the cache drops it, and the
request is retried once, on whichever backend is chosen next. So does a
server that answers a request 401, 403 or 404 (a key it refuses, a model it
does not have) while another backend is free, and that backend is skipped for
``FAILED_COOLDOWN`` seconds as well. With none free, nothing is ended, as the
refusal may be the request's own (a moderation 403): the request alone is
NoBackend (503), naming what the server answered, which stops an eval run or a
workflow's page rather than fail each row. Any other refusal (a 400) is the
request's own. A load itself sends the server nothing.

The cache holds what runs the chosen backend, under the entry's ID: a
ServerModel, which talks to a server, or a hub backend's model itself. To the
cache it is like any other model: loaded on demand, counted
against MAX_MEMORY_GB by its backend's ``memory_gb`` (estimated from the
weights for cmd and hub backends; none for a server elsewhere), evicted when
idle. Stopping a started server returns all of its memory, and a crash in it (a
Metal abort, an out-of-memory kill) takes down only that model.

Where the parts are:

- resolving an entry (the probes, the choice, the fallback) and ServerModel: model.py;
- what MODEL_SERVERS_FILE and /admin say: entries.py;
- the entries in effect: registry.py;
- the servers this service starts: processes.py;
- the requests to a server (chat, completions, embeddings, rerank,
  transcriptions): openai_client.py.

The names the rest of the service uses are imported here, so ``models.servers``
is the one module to import.
"""

from .entries import (  # noqa: F401  (the names the rest of the service uses, through models.servers)
    MODEL_ID, PROVIDER_NAME, REMOTE_TASKS, ModelEntry, Provider, ServerSpec, ServerStore, dump_entry, is_key_variable,
    key_variable, new_commands, parse_specs, provider_key, tasks,
)
from .model import NoBackend, ServerModel, probe  # noqa: F401
from .processes import _free_port, _processes, _sleeping, stop_all  # noqa: F401
from .registry import (  # noqa: F401
    configured, key_changed, load_configured, register_specs, reload, restored, serving, specs,
)
