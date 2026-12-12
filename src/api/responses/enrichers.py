"""/enrich and /enrichers."""

from typing import Any

from pydantic import ConfigDict

from enrichers import runner as enricher_runner
from enrichers.spec import EnricherSpec, EntityType, Terms
from .common import OPEN, Json, Out


class EnricherState(Out):
    requests_in_window: int
    limit: int | None
    cooldown_until: float | None


class EnricherInfo(EnricherSpec):
    """One enricher with what decides whether it runs: GET /enrichers lists these."""
    # Every field of the spec is in the answer, defaults included: required in the schema.
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    # Shipped with the service
    builtin: bool
    # A spec saved from /admin replaces the built-in version
    overridden: bool
    # The env var has a value
    secret_set: bool
    # Its terms are in ENRICHER_TERMS
    allowed: bool
    # enabled, allowed, and its key set unless optional
    usable: bool
    state: EnricherState


class EnricherList(Out):
    enrichers: list[EnricherInfo]
    terms_allowed: list[Terms]
    types: list[EntityType]


EnrichStatus = enricher_runner.Status


class EnrichResult(Out):
    enricher: str
    status: EnrichStatus
    outputs: Json
    # The service's reply, null when none
    raw: Any
    cached: bool
    observed_at: float | None
    expires_at: float | None
    ms: int | None
    http_status: int | None
    error: str | None
    terms: Terms
    attribution: str | None


class EnrichResponse(Out):
    # Normalised
    value: str
    type: EntityType
    results: list[EnrichResult]
    # First ok value per output name
    merged: Json
    # Output name -> the enricher it came from
    sources: dict[str, str]


class SentRequest(Out):
    method: str
    url: str
    headers: dict[str, str]


class SecretSaved(Out):
    # The variable the API key is kept in, and whether it holds one now
    secret: str
    secret_set: bool


class EnricherTest(Out):
    value: str
    type: EntityType
    result: EnrichResult
    # The resolved request, the secret already masked
    request: SentRequest | None
