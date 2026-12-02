"""
Vector fields: a part of TableStore (tables.py, where the model is told).

A vector field is a FLOAT[dimensions] column, made with the field (a schema put
or a new table, never a write) and dropped with it, vectors and all. A field
with a model has its dimensions found when it is made, by embedding a probe
text (``_probed``).

A field with a model is embedded from its text by the async writes, one batch
per write, before their blocking part (``_embedded``). That comes after the
owner, the rows and the table's room are checked, so a write refused for any of
them spends no model time. The model runs through ``embed``, which api/app.py
builds on the model manager, since db/ cannot import models/ (``prompts`` and
``rerank`` too). A model outside ALLOWED_MODELS is refused there. The rows a
table held before its field was made have no vectors until a fill embeds them,
a batch at a time (``fill_vectors``, which ingest/ runs as a task).

``search`` finds the ``k`` rows nearest a vector, or a text embedded by the
field's model, among those the filters and full-text words select. It computes
every such row's distance, so a table with a vector field holds at most
``vector_max_rows`` rows (VECTOR_MAX_ROWS), past which a write is refused
(TooLarge). A search can rank by the text's words too (hybrid, ``fused``), and
read its results again with a rerank model (``_reranked``). A caller that
will search a table by many texts (a workflow's Search node) checks it first
with ``check_search``, which gives the model its texts are embedded with. Row
lists, searches, bulk reads and the graph view leave the vectors out (hundreds
of numbers a row); reading one row gives it whole.

The field's prompts go before the texts its model embeds: the document prompt
before a row's, the query prompt before a search's. Left out when the field is
made, they are the model's own prompts named ``query`` and ``document``
(``prompts``: sentence-transformers' config, through the model manager), or
none. A model whose prompts have other names (Harrier's web_search_query) is
refused, its prompts listed, since which one a search wants is the admin's to
say.
"""

import logging
from dataclasses import replace
from typing import Any
from collections.abc import Awaitable, Callable, Sequence

from core.errors import TooLarge, Unavailable

from .engine import quote, retried
from .schema import (row_type, any_words,
    check_name, check_row, EMPTY,
    Field, MAX_K, NotFound, TableError, TableSchema)
from .rows import Filters, Row

logger = logging.getLogger(__name__)

# The rows a table with a vector field holds at most unless told otherwise (VECTOR_MAX_ROWS is the service's).
VECTOR_MAX_ROWS = 100_000
# A search reads every vector of its table, about 2 ns a number: past this many (some 4 ms) it is a long call, so a
# large table's searches never hold the threads quick reads need, and a small table's never wait behind a long query.
LONG_SEARCH_NUMBERS = 2_000_000

# A vector field's distance to the search's vector ($_tk_vector), lower nearer, by its similarity: 1 minus the cosine,
# the squared distance, and -(1 + the dot product) / 2 (-1 to 0 for unit vectors).
DISTANCES = {
    "COSINE": "array_cosine_distance({f}, {v})",
    "EUCLIDEAN": "pow(array_distance({f}, {v}), 2)",
    "DOT_PRODUCT": "-(1 + array_inner_product({f}, {v})) / 2",
}

# How many times k rows a hybrid search takes from each of its two rankings before it fuses them, and a search with a
# reranker gives it to read: at most MAX_K.
DEPTH = 4
# Reciprocal rank fusion's constant: a row's score is the sum of 1 / (RRF_K + its rank) over the rankings it is in.
# 60 is the paper's (Cormack, Clarke and Büttcher, 2009), and Elasticsearch's default.
RRF_K = 60


# What a vector field's dimensions are found by, when it is made with a model and without them.
PROBE = "dimension probe"


# An embedding model's vectors for texts, and the tokens they took: (model, texts) -> (vectors, tokens).
Embed = Callable[[str, list[str]], Awaitable[tuple[list[list[float]], int]]]
# An embedding model's own prompts, by name: model -> {name: text}.
Prompts = Callable[[str], Awaitable[dict[str, str]]]
# A rerank model's scores for documents, in their order, and the tokens they took: (model, query, documents) ->
# (scores, tokens).
Rerank = Callable[[str, str, list[str]], Awaitable[tuple[list[float], int]]]


class Vectors:
    """TableStore's vector fields: embedding, room, nearest rows (a mixin: tables.py builds the store)."""

    def _check_room(self, workspace: str, table: str, schema: TableSchema, ids: Sequence[str], db=None) -> None:
        """TooLarge if writing rows with these ids would add rows to a table with a vector field past
        ``vector_max_rows``. The one rule of every write: rows already there are written again freely, even in a table
        that holds more than the cap (lowered since), as only new ones make its searches slower."""
        if schema.vector is None or not ids or not self._has(workspace, table):
            return
        t, ids = row_type(workspace, table), list(dict.fromkeys(ids))
        have = self._query(f"SELECT count(*) AS n FROM {t}", db=db)[0]["n"]
        if have + len(ids) <= self.vector_max_rows:
            return
        there = self._query(f"SELECT count(*) AS n FROM {t} WHERE id = ANY($ids)", {"ids": ids}, db)[0]["n"]
        if there < len(ids) and have + len(ids) - there > self.vector_max_rows:
            raise TooLarge(f"{workspace}/{table} would hold {have + len(ids) - there} rows, past VECTOR_MAX_ROWS "
                           f"({self.vector_max_rows}): a search computes every row's distance, so its time grows "
                           "with them")

    async def _embedding(self, model: str, texts: list[str]) -> tuple[list[list[float]], int]:
        if self.embed is None:
            raise Unavailable("Vector fields with a model need the model manager to embed with")
        return await self.embed(model, texts)

    async def _probed(self, workspace: str, table: str, schema: TableSchema, owner: str | None) -> TableSchema:
        """The schema, its vector field's dimensions found by embedding a probe text with its model when the field is
        made now: so a model that does not embed, or one outside ALLOWED_MODELS, is refused before anything changes,
        and dimensions given are checked against the model's. Prompts left out are the field's as it is, or, for a
        field made now, the model's (``_model_prompts``). The owner is checked first."""
        field = schema.vector
        if field is None or field.model is None:
            return schema
        await self._loaded_now()
        self._check_owner(workspace, [table], owner, rows=False)
        was = self._tables(workspace).get(table, EMPTY).vector
        if was is not None and (was.name, was.model) == (field.name, field.model):
            field = replace(field, query_prompt=_given(field.query_prompt, was.query_prompt),
                            document_prompt=_given(field.document_prompt, was.document_prompt))
        if was is not None and replace(field, dimensions=was.dimensions).vector_options == was.vector_options \
                and field.dimensions in (None, was.dimensions):
            dimensions = was.dimensions  # the field as it is: no model time spent
        else:
            vectors, _ = await self._embedding(field.model, [PROBE])
            dimensions = len(vectors[0])
            if field.dimensions is not None and field.dimensions != dimensions:
                raise TableError(f"{field.name}: {field.model} makes vectors of {dimensions} numbers, "
                                 f"not {field.dimensions}")
            if field.query_prompt is None or field.document_prompt is None:
                query, document = await self._model_prompts(field)
                field = replace(field, query_prompt=_given(field.query_prompt, query),
                                document_prompt=_given(field.document_prompt, document))
        return replace(schema, fields={**schema.fields, field.name: replace(field, dimensions=dimensions)})

    async def _model_prompts(self, field: Field) -> tuple[str, str]:
        """The query and document prompts of the field's model: those it names query and document, "" for one it
        lacks. TableError when the query prompt is left out and the model has prompts but none named query."""
        prompts = await self.prompts(field.model) if self.prompts is not None else {}
        if field.query_prompt is None and prompts and "query" not in prompts:
            named = "; ".join(f"{name}: {text!r}" for name, text in prompts.items())
            raise TableError(f"{field.name}: {field.model} names its prompts {named}, none of them query: give the "
                             f"field's query_prompt (and document_prompt, \"\" for none)")
        return prompts.get("query", ""), prompts.get("document", "")

    async def search(self, workspace: str, table: str, *, vector: list[float] | None = None,
                     text: str | None = None, k: int = 10, filters: Filters = (),
                     words: str | None = None, hybrid: bool = False, rerank: str | None = None) -> dict[str, Any]:
        """The ``k`` rows nearest ``vector``, or ``text`` embedded with the vector field's model, nearest first,
        among those the filters (as the list's) and the full-text ``words`` (as its _search) select: ``{results:
        [{row, distance}], tokens}``, the rows without their vector, ``tokens`` only when a text was embedded. A
        distance is the field's similarity's (``DISTANCES``), lower nearer: for COSINE 1 minus the cosine, for
        EUCLIDEAN the squared distance (0 for both is the same vector), for DOT_PRODUCT -(1 + the dot product) / 2
        (-1 to 0 for unit vectors). Every row the filters and words select is compared: the nearest are exact.

        With ``hybrid``, the text's words rank the rows too: the nearest rows and those the full-text index scores
        best for the words (schema.any_words), ``DEPTH`` times ``k`` of each, are fused by their ranks
        (``fused``), best first, each with its ``score``; a row only the words found has no distance.

        With a ``rerank`` model, ``DEPTH`` times ``k`` rows found so are read by it, the text against each row's
        ``from`` text, and the ``k`` it scores best come back, best first, each with its score (``_reranked``)."""
        await self._loaded_now()
        if (vector is None) == (text is None):
            raise TableError("Search by a vector or by a text: one of them")
        field = self._searched(workspace, table, text is not None, hybrid)
        if not 1 <= k <= MAX_K:
            raise TableError(f"k is 1 to {MAX_K}")
        if rerank is not None and text is None:
            raise TableError("A reranker reads the text against each row's: search by a text")
        asked, ranking = text, text if hybrid else None
        tokens = None
        if text is not None:
            text = (field.query_prompt or "") + text
            if self.embed_max_chars is not None and len(text) > self.embed_max_chars:
                raise TableError(f"The text with {field.name}'s query prompt is {len(text)} characters, past "
                                 f"MAX_INPUT_CHARS ({self.embed_max_chars})")
            vectors, tokens = await self._embedding(field.model, [text])
            vector = vectors[0]
        field.check({field.name: vector})
        depth = min(MAX_K, DEPTH * k) if hybrid or rerank is not None else k
        keep = depth if rerank is not None else k
        # With words to find, the full-text index may be rebuilt first: a long call too (db/engine.py, Database).
        long = words is not None or ranking is not None
        if not long:
            rows = await self._run(lambda: self._query(f"SELECT count(*) AS n FROM {row_type(workspace, table)}")[0]["n"])
            long = rows * len(vector) > LONG_SEARCH_NUMBERS
        results = await self._run(self._search, workspace, table, field, vector, keep, depth, filters, words, ranking,
                                  long=long)
        if rerank is not None:
            results, read = await self._reranked(rerank, asked, field, results, k)
            tokens += read
        return {"results": results, **({"tokens": tokens} if tokens is not None else {})}

    async def check_search(self, workspace: str, table: str, hybrid: bool = False) -> str:
        """The model a search of the table by a text embeds the text with, for a caller that will search it by texts
        (a workflow's Search node) to check first, as ``search`` does: NotFound without the table, TableError without
        a vector field with a model, or for ``hybrid``, without a full-text field."""
        await self._loaded_now()
        return self._searched(workspace, table, True, hybrid).model

    def _searched(self, workspace: str, table: str, by_text: bool, hybrid: bool) -> Field:
        """The vector field a search of the table goes by, checked for a search by a text and for ``hybrid``."""
        if not self._has(workspace, table):
            raise NotFound(f"No table {table!r} in {workspace!r}")
        schema = self._schema(workspace, table)
        field = schema.vector
        if field is None:
            raise TableError(f"{table} has no vector field to search: add one to its schema")
        if hybrid and not by_text:
            raise TableError("hybrid ranks by a text's words as well as its meaning: search by a text")
        if hybrid and not schema.fulltext:
            raise TableError(f"{table} has no full-text field for hybrid to rank its words by: make a string field "
                             "full-text in its schema")
        if by_text and field.model is None:
            raise TableError(f"{table}.{field.name} has no model to embed a text with: search by a vector of "
                             f"{field.dimensions} numbers")
        return field

    def _search(self, workspace: str, table: str, field: Field, vector: list[float], keep: int, depth: int,
                filters: Filters, words: str | None, ranking: str | None) -> list[dict[str, Any]]:
        """The search's hits: the ``keep`` nearest rows, or with a ``ranking`` text, the ``keep`` best of the
        ``depth`` nearest and the ``depth`` its words find best, fused."""
        nearest = self._nearest(workspace, table, field, vector, depth, filters, words)
        scores = None
        ids = [i for i, _ in nearest][:keep]
        if ranking is not None:
            best = fused([i for i, _ in nearest], self._best_by_words(workspace, table, filters, words, ranking,
                                                                      depth))[:keep]
            ids, scores = [i for i, _ in best], dict(best)
        distances = dict(nearest)
        # The rows are read apart: a row's own field named distance would be lost among the neighbors' fields.
        rows = {r["id"]: r for r in self._bulk_get(workspace, table, ids)}
        return [{"row": rows[i], **({"distance": distances[i]} if i in distances else {}),
                 **({"score": scores[i]} if scores is not None else {})} for i in ids if i in rows]

    def _nearest(self, workspace: str, table: str, field: Field, vector: list[float], k: int, filters: Filters,
                 words: str | None) -> list[tuple[str, float]]:
        """The ids of the ``k`` rows nearest ``vector`` among those the filters and words select, with their
        distances, nearest first."""
        source, where, params = self._filtered(workspace, table, filters, words)
        distance = DISTANCES[field.similarity].format(f=quote(field.name), v=f"$_tk_vector::FLOAT[{int(field.dimensions)}]")
        has = f"{quote(field.name)} IS NOT NULL"
        where = f"{where} AND {has}" if where else f" WHERE {has}"
        params.update(_tk_vector=[float(x) for x in vector], _tk_k=k)
        hits = self._query(f"SELECT id, {distance} AS distance FROM {source or row_type(workspace, table)}{where} "
                           "ORDER BY distance, id LIMIT $_tk_k", params)
        return [(h["id"], h["distance"]) for h in hits]

    def _best_by_words(self, workspace: str, table: str, filters: Filters, words: str | None, text: str,
                       limit: int) -> list[str]:
        """The ids of the ``limit`` rows the full-text index scores best for the text's words (any of them; those
        of ``words`` as well, when given), among those the filters select, best first."""
        rank = any_words(text)
        if rank is None:
            return []
        source, where, params = self._filtered(workspace, table, filters, words, rank)
        params["_tk_limit"] = limit
        rows = self._query(f"SELECT id FROM {source}{where} ORDER BY _score DESC NULLS FIRST, id LIMIT $_tk_limit",
                           params)
        return [r["id"] for r in rows]

    async def _reranked(self, model: str, text: str, field: Field, hits: list[dict[str, Any]],
                        k: int) -> tuple[list[dict[str, Any]], int]:
        """The ``k`` hits the rerank ``model`` scores best for ``text``, reading each row's ``from`` text, best first,
        each with the reranker's score in place of the fused one, and the tokens it took. A row with no such text
        to read (one a hybrid search found by the words of other full-text fields) comes after them, unscored."""
        if self.rerank is None:
            raise Unavailable("A search with a reranker needs the model manager to rerank with")
        has_text = [isinstance(h["row"].get(field.from_), str) and h["row"][field.from_].strip() != "" for h in hits]
        read = [h for h, has in zip(hits, has_text) if has]
        # A row written before its table had the vector field was never checked for length (nothing embedded it):
        # its text is cut to MAX_INPUT_CHARS, the longest a model is given.
        documents = [h["row"][field.from_][:self.embed_max_chars] for h in read]
        scores, tokens = await self.rerank(model, text, documents) if read else ([], 0)
        ranked = [{**h, "score": score} for score, h in sorted(zip(scores, read), key=lambda pair: -pair[0])]
        unread = [{key: value for key, value in h.items() if key != "score"} for h, has in zip(hits, has_text) if not has]
        return (ranked + unread)[:k], tokens

    async def _embedded(self, workspace: str, puts: dict[str, list[Row]], owner: str | None,
                        patch: bool = False, touched: Sequence[str] = (),
                        refused: list[tuple[int, str]] | None = None) -> dict[str, list[Row]]:
        """``puts`` (table -> rows) with the vector of each table's field with a model embedded from the row's text,
        or null for a row without one: one batch per model, whatever the rows' tables. As a ``patch``, a row that
        leaves the text out leaves the vector as it is. TableError for a row that sends the vector itself, or whose
        text is longer than the embedder takes. Before any model time is spent, what the blocking write would
        refuse anyway is checked: the owner of every table the write touches (``puts``' and ``touched``: a
        transaction's deletes and edges), and, when there are texts to embed, the rows as their tables' schemas
        have them (not a patch's, which is merged into a row first) and the room left in a table with a vector
        field (``vector_max_rows``). What only the write itself finds (an insert's id taken, a unique value) comes
        after the model has run. The rows given are not changed. With ``refused``, a row those checks refuse is
        None in its place, and its index and why are added to it."""
        await self._loaded_now()
        tables = self._tables(workspace)
        self._check_owner(workspace, [*puts, *touched], owner)
        fields = {table: schema.vector for table, schema in tables.items()
                  if table in puts and schema.vector is not None and schema.vector.model is not None}
        if not fields:
            return puts
        wanted: dict[str, list[tuple[Row, Field, str]]] = {}
        out: dict[str, list[Row]] = {}
        for table, rows in puts.items():
            schema, field = tables.get(check_name("table", table), EMPTY), fields.get(table)
            out[table] = []
            for i, row in enumerate(rows):
                try:
                    row, text = self._prepared(table, schema, field, row, patch)
                except TableError as e:
                    if refused is None:
                        raise
                    refused.append((i, str(e)))
                    row, text = None, None
                if text is not None:
                    wanted.setdefault(field.model, []).append((row, field, text))
                out[table].append(row)
        if wanted and not patch:
            def check_room() -> None:
                for table in fields:
                    self._check_room(workspace, table, tables[table], [row["id"] for row in out[table] if row])
            await self._run(check_room)
        for model, items in wanted.items():
            vectors, _ = await self._embedding(model, [text for _, _, text in items])
            for (row, field, _), embedded in zip(items, vectors):
                if len(embedded) != field.dimensions:
                    raise TableError(f"{model} made a vector of {len(embedded)} numbers, but {field.name} holds "
                                     f"{field.dimensions}")
                row[field.name] = embedded
        return out

    def _prepared(self, table: str, schema: TableSchema, field: Field | None, row: Row,
                  patch: bool) -> tuple[Row, str | None]:
        """A row as ``_embedded`` writes it, its vector to be embedded, with the text to embed (None for none).
        TableError for a row that sends the vector itself, whose text is too long, or that breaks its schema."""
        text = None
        if field is not None and isinstance(row, dict):
            if row.get(field.name) is not None:
                raise TableError(f"{field.name} is embedded from {field.from_}: a row does not send it")
            if not patch or field.from_ in row:
                row = {**row, field.name: None}
                found = row.get(field.from_)
                if isinstance(found, str) and found.strip():
                    text = (field.document_prompt or "") + found
                    self._check_text(table, row, field, text)
        if not patch:
            check_row(row, schema)
        return row, text

    # ------------------------------------------------------------- filling
    def _model_field(self, workspace: str, table: str) -> Field:
        """The table's vector field with a model: NotFound for a table that is not there, Forbidden for one the
        service keeps (whose owner writes its rows), TableError for one without such a field."""
        if not self._has(workspace, table):
            raise NotFound(f"No table {table!r} in {workspace!r}")
        self._check_owner(workspace, [table], None, rows=False)
        field = self._schema(workspace, table).vector
        if field is None or field.model is None:
            raise TableError(f"{workspace}/{table} has no vector field with a model to embed its rows with")
        return field

    async def without_vectors(self, workspace: str, table: str) -> int:
        """How many rows have the text the table's vector field is embedded from but no vector (written before the
        field was made, say). Refused as ``_model_field``."""
        await self._loaded_now()
        field = self._model_field(workspace, table)
        return await self._run(lambda: self._query(f"SELECT count(*) AS n FROM {row_type(workspace, table)} "
                                                   f"WHERE {_unembedded(field)}")[0]["n"])

    async def fill_vectors(self, workspace: str, table: str, after: str, limit: int) -> dict[str, Any]:
        """Embed, as one batch, the next ``limit`` rows by id after ``after`` that have the text the vector field is
        embedded from but no vector: ``{filled, too_long, last}``, ``last`` the id of the last row read (None when
        none was left). A row whose text with its prompt is past ``embed_max_chars`` is left without, counted in
        ``too_long``, as a write refuses it. A row written again meanwhile keeps the vector its write made. Refused as
        ``_model_field``, and TableError for a field that changed meanwhile. The rows' ``_seq`` stay as they are:
        none of their fields changed, so a workflow reading only new rows does not read them again."""
        await self._loaded_now()
        field = self._model_field(workspace, table)
        rows = await self._run(self._next_unembedded, workspace, table, field, after, limit)
        prompt = field.document_prompt or ""
        fits = [r for r in rows if self.embed_max_chars is None or len(prompt + r["text"]) <= self.embed_max_chars]
        filled = 0
        if fits:
            vectors, _ = await self._embedding(field.model, [prompt + r["text"] for r in fits])
            if any(len(v) != field.dimensions for v in vectors):
                raise TableError(f"{field.model} made vectors that are not of {field.dimensions} numbers, as "
                                 f"{field.name} holds")
            filled = await self._run(self._set_vectors, workspace, table, field,
                                     [r["id"] for r in fits], [r["text"] for r in fits], vectors)
        return {"filled": filled, "too_long": len(rows) - len(fits), "last": rows[-1]["id"] if rows else None}

    def _next_unembedded(self, workspace: str, table: str, field: Field, after: str, limit: int) -> list[Row]:
        return self._query(f"SELECT id, {quote(field.from_)} AS text FROM {row_type(workspace, table)} WHERE "
                           f"{_unembedded(field)} AND id > $after ORDER BY id LIMIT $n", {"after": after, "n": limit})

    @retried
    def _set_vectors(self, workspace: str, table: str, field: Field, ids: list[str], texts: list[str],
                     vectors: list[list[float]]) -> int:
        """Set the vectors of the rows that still have no vector and still have the text each was embedded from, under
        the table's gate, so its schema cannot change meanwhile; how many. Again after a write that held one of the
        rows: what it changed, the WHERE leaves."""
        with self._writing(workspace, [table]) as db:
            if not self._has(workspace, table) or self._schema(workspace, table).vector != field:
                raise TableError(f"The vector field of {workspace}/{table} changed while its rows were embedded")
            v, text = quote(field.name), quote(field.from_)
            return db.execute(
                f"UPDATE {row_type(workspace, table)} AS r SET {v} = u.v::FLOAT[{int(field.dimensions)}] FROM "
                "(SELECT unnest($ids) AS id, unnest($texts) AS text, unnest($vectors) AS v) AS u "
                f"WHERE r.id = u.id AND r.{v} IS NULL AND r.{text} = u.text",
                {"ids": ids, "texts": texts, "vectors": [[float(x) for x in vector] for vector in vectors]})

    def _check_text(self, table: str, row: Row, field: Field, text: str) -> None:
        """TableError, naming the row, its text field and the limit, for a text (its prompt in) longer than the
        embedder takes: its own refusal would say only that the request was invalid."""
        if self.embed_max_chars is not None and len(text) > self.embed_max_chars:
            which = f"Row {row['id']!r} of {table}" if isinstance(row.get("id"), str) else f"A row of {table}"
            what = f"{field.from_} with its prompt" if field.document_prompt else field.from_
            raise TableError(f"{which}: {what} is {len(text)} characters, past MAX_INPUT_CHARS "
                             f"({self.embed_max_chars}), the longest text a model is given to embed")


def _unembedded(field: Field) -> str:
    """SQL that holds for a row with no vector whose text is not blank: one a write would have embedded."""
    return f"{quote(field.name)} IS NULL AND regexp_matches({quote(field.from_)}, '\\S')"


def _given(value: str | None, otherwise: str | None) -> str | None:
    """``value``, or ``otherwise`` when it was left out (None)."""
    return otherwise if value is None else value


def fused(*rankings: Sequence[str]) -> list[tuple[str, float]]:
    """Rankings of ids (best first) as one, by reciprocal rank fusion: each id scores the sum of 1 / (RRF_K + its
    rank, from 1) over the rankings it is in, so two unlike scores (a distance, a full-text score) need no common
    scale. Best first; ids that tie stay in the order first met."""
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, id in enumerate(ranking, 1):
            scores[id] = scores.get(id, 0.0) + 1 / (RRF_K + rank)
    return sorted(scores.items(), key=lambda item: -item[1])
