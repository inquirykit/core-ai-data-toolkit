"""
Refs: the tables of a workspace joined by their rows' ids, a part of TableStore
(tables.py, where the model is told). A ref field (schema.py) holds the id of a
row of another table of the workspace (``to``), or with ``list`` a list of ids.
Declaring the field is all it takes: the ids are its values, so a filter, a
sort and a view's SQL join on it as on any column.

Writes. Every id a write leaves in a ref field must name a row that is there
when the write commits, or the write is refused (400). It is checked once the
write's rows are written and deleted, so one transaction may write rows that
refer to each other in any order, or delete a row and the rows that refer to it
together.

Deletes. The rows whose ref field holds a deleted row's id follow the field's
``on_delete``: ``restrict`` (the default) refuses the delete while any are left
(409); ``unset`` takes the id out (the field null, the id out of its list);
``cascade`` deletes them too, and what refers to them in turn. One delete
makes MAX_CASCADE such changes at most (a row unset by one ref and deleted by
another is two): past that it is refused (413) as it reaches them, and the rows
that refer are deleted first, in batches. A table that a
ref of another table names cannot be dropped until that field goes or names
another table; dropping the workspace drops them all.

Locks. The checks and cascades read and write the tables in the write's
transaction. A write that touches a joined table (one with a ref field, or one
a ref names) takes the workspace's ref lock and the gates of every joined table
(rows.py's ``_writing``); a schema change or a drop takes the lock too. So a
delete and a write naming the deleted row never pass each other unseen, and a
cascade never writes into a table whose schema is changing.

Reads. ``_expand`` follows refs from the rows a list or a get returns. A ref
field's name gives the row it names (a list of them for a list field).
``table:field`` gives the rows of ``table`` whose ref ``field`` names the row:
at most BACK_LIMIT, the lowest ids, with the parent's ``_expand_more`` naming
the steps that held more (a filtered list of that table pages them all). A dot
goes on from there (``order_items:order.product``), EXPAND_DEPTH steps at most.
What was found goes under the row's ``_expand``, by the step's name, so the ref
field keeps its id. Each step is one query for the rows of every row before it,
never one per row.

Names. What the Data pages show a row a ref names by, rather than whole rows:
its *name*, the text of its first field of NAMING that it holds as a text,
declared or not, else of the table's first declared text field; cut to
NAME_CHARS, so a long text is never sent whole, and none (null) when the row has
no such text, or only spaces. ``row_names`` gives them by id, ``pick_rows`` the
rows whose id or name holds a text (a picker's), and ``referrer_counts`` how
many rows of each ref field naming a table name each of its rows.
"""

import re
import threading
from typing import Any
from collections.abc import Sequence

from core.errors import TooLarge

from .engine import SEQUENCE, Conn, Where, on_long_pool, on_pool, quote
from .workspaces import Workspaces
from .schema import EMPTY, NAME, REF, Conflict, Field, TableError, TableSchema, ordered, row_type

# How many changes a delete makes at most to rows that refer to deleted ones (each step's rows, through every ref and
# cascade: a row unset by one ref and deleted by another counts twice).
MAX_CASCADE = 10000
# How many steps an expanded path takes at most (author.team.lead), and how many rows of one table a step back
# (``table:field``) gives a row at most.
EXPAND_DEPTH = 3
BACK_LIMIT = 100
# The rows one read expands to at most, every step's together: past it the read is refused, not cut.
EXPAND_MAX = 10000
# The fields a row is named by, first to last, before the table's first declared text field (the module's docstring);
# the pages label a graph's nodes by the same ones (frontend/src/admin/data/refs.ts, tests/test_vocabularies.py).
NAMING = ("name", "title", "label")
# The longest name given: a name is a label, and a table named by a long text would send each whole.
NAME_CHARS = 200
# A step of an expanded path: a ref field of the table it starts from, or table:field, a ref field of that table
# naming the one it starts from.
STEP = re.compile(r"^(?:(" + NAME.pattern.strip("^$") + r"):)?([A-Za-z][A-Za-z0-9_]{0,127})$")

Row = dict[str, Any]
# What an expanded path does, step by step: (its name, the table it reaches, the ref field it follows, whether it
# follows it back, and the steps that go on from there).
Plan = list[tuple[str, str, Field, bool, "Plan"]]


def expand_tree(text: str) -> dict[str, Any]:
    """``_expand``'s paths (comma-separated, steps joined by dots) as a tree of steps; TableError for a bad one."""
    tree: dict[str, Any] = {}
    for path in text.split(","):
        steps = path.strip().split(".")
        if len(steps) > EXPAND_DEPTH:
            raise TableError(f"Expand {path.strip()!r}: {EXPAND_DEPTH} steps at most")
        node = tree
        for step in steps:
            if not STEP.match(step):
                raise TableError(f"Expand {path.strip()!r}: each step is a ref field, or table:field for the rows "
                                 "whose ref field names the row")
            node = node.setdefault(step, {})
    return tree


class Refs(Workspaces):
    """TableStore's ref fields: their checks, deletes and expansions (a part of TableStore: tables.py)."""

    # ------------------------------------------------------------------ the joins
    def _ref_lock(self, workspace: str) -> threading.RLock:
        """The workspace's ref lock (the module's docstring)."""
        with self._gates_lock:
            return self._ref_locks.setdefault(workspace, threading.RLock())

    def _joined(self, workspace: str) -> set:
        """The workspace's tables with a ref field, and those a ref names."""
        joined = set()
        for name, schema in (self._load().get(workspace) or {}).items():
            for f in schema.fields.values():
                if f.type == REF:
                    joined.update((name, f.to))
        return joined

    def _referrers(self, workspace: str, table: str) -> list[tuple[str, Field]]:
        """The ref fields of the workspace naming ``table``: (their table, the field)."""
        return [(name, f) for name, schema in self._tables(workspace).items() for f in schema.fields.values()
                if f.type == REF and f.to == table]

    @on_pool
    def reached_by_delete(self, workspace: str, table: str) -> tuple[set[str], set[str]]:
        """The tables whose rows a delete from ``table`` may delete in turn (its referrers' cascades, and theirs), and
        those whose rows it may change (an unset, which gives a row a new write number): for a check made before it
        (a workflow's Table delete, as it is saved)."""
        deleted: set[str] = set()
        changed: set[str] = set()
        waiting = [table]
        while waiting:
            for name, f in self._referrers(workspace, waiting.pop()):
                if f.on_delete == "unset":
                    changed.add(name)
                elif f.on_delete == "cascade" and name not in deleted:
                    deleted.add(name)
                    waiting.append(name)
        return deleted, changed

    def _check_ref_targets(self, workspace: str, table: str, schema: TableSchema) -> None:
        """TableError unless each ref field of the schema names another table of the workspace that is neither a
        bucket, whose rows are files, nor a kept table, whose keeper deletes rows without asking."""
        refs = [f for f in schema.fields.values() if f.type == REF]
        if refs and self.keeper(table) is not None:
            raise TableError(f"{table} is kept by {self.keeper(table)}: its fields cannot be refs")
        for f in refs:
            if f.to == table:
                raise TableError(f"{f.name}: a ref names the rows of another table, not those of {table}")
            if not self._has(workspace, f.to):
                raise TableError(f"{f.name}: there is no table {f.to!r} in {workspace!r} to refer to")
            if self._schema(workspace, f.to).bucket:
                raise TableError(f"{f.name}: {f.to} is a bucket, whose rows are files: a ref names a table's rows")
            if self.keeper(f.to) is not None:
                raise TableError(f"{f.name}: {f.to} is kept by {self.keeper(f.to)}, which deletes its rows without "
                                 "asking: a ref cannot name it")

    def _check_unreferenced(self, workspace: str, table: str) -> None:
        """Conflict while a ref field of another table names this one."""
        others = [f"{name}.{f.name}" for name, f in self._referrers(workspace, table)]
        if others:
            raise Conflict(f"{', '.join(others)} refer to {table}: remove those fields, or point them elsewhere, "
                           "before dropping it")

    # ------------------------------------------------------------------ writes
    def _dangling(self, db: Conn, workspace: str, table: str, f: Field,
                  ids: Sequence[str] | None = None) -> list[dict[str, Any]]:
        """Up to three (id, v) of the table's rows (those of ``ids``, or all) whose ref field ``f`` holds an id
        ``v`` its table has no row of. A write's ids (``ids``) are looked up by their values: DuckDB finds up to 50
        values of ``id = ANY`` in the table's index, where a join reads the whole table (about 50 ms at 10M rows)."""
        col = quote(f.name)
        held = f"unnest({col})" if f.list else col
        if ids is not None:
            written = f"SELECT id, {held} AS v FROM {row_type(workspace, table)} WHERE {col} IS NOT NULL AND id = ANY($ids)"
            values = [r["v"] for r in self._query(f"SELECT DISTINCT v FROM ({written})", {"ids": list(ids)}, db)]
            there = {r["id"] for r in self._query(f"SELECT id FROM {row_type(workspace, f.to)} "
                                                  "WHERE id = ANY($values)", {"values": values}, db)}
            missing = [v for v in values if v not in there]
            if not missing:
                return []
            return self._query(f"SELECT id, v FROM ({written}) WHERE v = ANY($missing) ORDER BY id LIMIT 3",
                               {"ids": list(ids), "missing": missing}, db)
        return self._query(
            f"SELECT id, v FROM (SELECT id, {held} AS v FROM {row_type(workspace, table)} WHERE {col} IS NOT NULL"
            f") AS w WHERE NOT EXISTS (SELECT 1 FROM {row_type(workspace, f.to)} AS r WHERE r.id = w.v) "
            "ORDER BY id LIMIT 3", None, db)

    def _check_ref_rows(self, db: Conn, workspace: str, table: str, old: TableSchema, new: TableSchema) -> None:
        """TableError, naming a few rows, when a ref field the schema change adds (or points elsewhere) holds ids
        its table has no row of. Run once the change is applied, in its transaction."""
        for name, f in new.fields.items():
            was = old.fields.get(name)
            if f.type != REF or (was is not None and (was.type, was.list, was.to) == (f.type, f.list, f.to)):
                continue
            bad = self._dangling(db, workspace, table, f)
            if bad:
                raise TableError("Rows there now do not fit the new schema: " + "; ".join(
                    f"{r['id']} ({f.name}: {f.to} has no row {r['v']!r})" for r in bad))

    @staticmethod
    def _holding(f: Field) -> str:
        """The condition that ref field ``f`` holds one of the ids ``$ids``."""
        return f"list_has_any({quote(f.name)}, $ids)" if f.list else f"{quote(f.name)} = ANY($ids)"

    def _settle_refs(self, db: Conn, workspace: str, written: dict[str, Sequence[str]],
                     deleted: dict[str, Sequence[str]]) -> None:
        """Within a write's transaction, once its rows are written and deleted: the rows referring to the deleted
        rows follow their field's on_delete (cascades, in turn, until none are left), then the write is refused
        while a restrict ref still names a deleted row (Conflict) or a written row names a row that is not there
        (TableError)."""
        joined = self._joined(workspace)
        if not joined & (set(written) | set(deleted)):
            return
        gone = {table: list(dict.fromkeys(ids)) for table, ids in deleted.items() if ids and table in joined}
        cascading = dict(gone)
        left = MAX_CASCADE

        def reached(table: str, f: Field, ids: list[str], what: str) -> list[dict[str, Any]]:
            """What the step reaches (``what`` of the rows holding ``ids``), within the rows the delete may still
            change: TooLarge past them, before they are read or written."""
            nonlocal left
            found = self._query(f"SELECT {what} FROM {row_type(workspace, table)} WHERE {self._holding(f)} "
                                f"LIMIT {left + 1}", {"ids": ids}, db)
            if len(found) > left:
                raise TooLarge(f"Deleting these rows would make more than {MAX_CASCADE} deletes or changes of rows "
                               f"that refer to them ({table}.{f.name} is {f.on_delete}): delete those first, in batches")
            left -= len(found)
            return found

        while cascading:
            more: dict[str, list[str]] = {}
            for target, ids in cascading.items():
                for table, f in self._referrers(workspace, target):
                    t = row_type(workspace, table)
                    if f.on_delete == "cascade":
                        hit = [r["id"] for r in reached(table, f, ids, "id")]
                        if hit:
                            self._delete_ids(db, workspace, table, hit)
                            more.setdefault(table, []).extend(hit)
                            gone.setdefault(table, []).extend(hit)
                    elif f.on_delete == "unset" and reached(table, f, ids, "1"):
                        # The rows changed take a new write number, as any write gives them (rows.py).
                        col = quote(f.name)
                        value = f"list_filter({col}, lambda _id: NOT list_contains($ids, _id))" if f.list else "NULL"
                        db.execute(f"UPDATE {t} SET {col} = {value}, _seq = nextval('{SEQUENCE}') "
                                   f"WHERE {self._holding(f)}", {"ids": ids})
            cascading = more
        for target, ids in gone.items():
            for table, f in self._referrers(workspace, target):
                if f.on_delete != "restrict":
                    continue
                held = self._query(f"SELECT id FROM {row_type(workspace, table)} WHERE {self._holding(f)} "
                                   "ORDER BY id LIMIT 4", {"ids": ids}, db)
                if held:
                    some = ", ".join(r["id"] for r in held[:3]) + (", ..." if len(held) > 3 else "")
                    raise Conflict(f"Rows of {table} ({some}) refer to the {target} deleted, by {f.name}: delete them "
                                   f"first, or make {table}.{f.name}'s on_delete cascade or unset")
        for table, ids in written.items():
            for f in self._schema(workspace, table).fields.values():
                if f.type != REF or not ids:
                    continue
                bad = self._dangling(db, workspace, table, f, ids)
                if bad:
                    r = bad[0]
                    raise TableError(f"{f.name} of {table} row {r['id']!r}: {f.to} has no row {r['v']!r}")

    # ------------------------------------------------------------------ reads
    def _plan(self, workspace: str, table: str, tree: dict[str, Any]) -> Plan:
        """The expanded paths of ``tree`` as steps from ``table``; TableError for a step that is not a ref."""
        tables = self._tables(workspace)
        plan: Plan = []
        for step, below in tree.items():
            other, _, name = step.rpartition(":")
            f = tables.get(other if other else table, EMPTY).fields.get(name)
            if f is None or f.type != REF or (other and f.to != table):
                forward = [n for n, g in tables.get(table, EMPTY).fields.items() if g.type == REF]
                back = [f"{t}:{g.name}" for t, g in self._referrers(workspace, table)]
                takes = ", ".join(forward + back) or "nothing: no ref names it, and it has none"
                raise TableError(f"Expand {step!r}: {table} expands {takes}")
            reached = other if other else f.to
            plan.append((step, reached, f, bool(other), self._plan(workspace, reached, below)))
        return plan

    def _expand_rows(self, workspace: str, rows: list[Row], plan: Plan, count: list[int]) -> None:
        """Put under each row's ``_expand`` what the plan's steps reach from it (the module's docstring), counting
        the rows found in ``count``: TooLarge past EXPAND_MAX."""
        if not plan or not rows:
            return
        for row in rows:
            row.setdefault("_expand", {})
        for step, reached, f, back, below in plan:
            found = self._back(workspace, rows, step, reached, f) if back else self._forward(workspace, rows, step, f)
            count[0] += len(found)
            if count[0] > EXPAND_MAX:
                raise TooLarge(f"Expanding these rows reads more than {EXPAND_MAX} rows: ask for fewer (_limit), or "
                               "expand fewer steps")
            self._expand_rows(workspace, found, below, count)

    def _forward(self, workspace: str, rows: list[Row], step: str, f: Field) -> list[Row]:
        """Each row's ``step``: the row its ref field names (the rows, in its list's order). The rows found."""
        ids: list[str] = []
        for row in rows:
            value = row.get(f.name)
            ids.extend(value if isinstance(value, list) else [value] if isinstance(value, str) else [])
        by_id = {r["id"]: r for r in self._bulk_get(workspace, f.to, list(dict.fromkeys(ids)))}
        for row in rows:
            value = row.get(f.name)
            if isinstance(value, list):
                row["_expand"][step] = [by_id[i] for i in value if i in by_id]
            elif isinstance(value, str) and value in by_id:
                row["_expand"][step] = by_id[value]
        return list(by_id.values())

    def _back(self, workspace: str, rows: list[Row], step: str, table: str, f: Field) -> list[Row]:
        """Each row's ``step``: the rows of ``table`` whose ref field names it, the lowest ids first, BACK_LIMIT at
        most (``_expand_more`` names the step when there were more). The rows found."""
        ids = [row["id"] for row in rows]
        # Up to one past the limit for each row, so a row with more is told; through a list, a row of the table once
        # for each id of its list.
        parent, source = quote(f.name), None
        if f.list:
            parent, source = "_parent", f"(SELECT *, unnest({quote(f.name)}) AS _parent FROM {row_type(workspace, table)})"
        found = self._read_rows(workspace, table, f" WHERE {parent} = ANY($ids) QUALIFY row_number() OVER "
                                f"(PARTITION BY {parent} ORDER BY id) <= $n ORDER BY id",
                                {"ids": ids, "n": BACK_LIMIT + 1}, source=source)
        of: dict[str, dict[str, Row]] = {i: {} for i in ids}
        for r in found:
            value = r.get(f.name)
            for i in (value if isinstance(value, list) else [value]):
                if i in of:
                    of[i].setdefault(r["id"], r)
        given: dict[str, Row] = {}
        for row in rows:
            held = list(of[row["id"]].values())
            if len(held) > BACK_LIMIT:
                row.setdefault("_expand_more", []).append(step)
            row["_expand"][step] = [given.setdefault(r["id"], ordered(r)) for r in held[:BACK_LIMIT]]
        return list(given.values())

    # ------------------------------------------------------------------ names
    @staticmethod
    def _name_sql(schema: TableSchema) -> str:
        """SQL for a row's name (the module's docstring), NULL when it has none: the first of NAMING it holds as a
        non-blank text (a declared text field, or one in ``_rest``), else the first declared text field's."""
        text = [n for n, f in schema.fields.items() if f.type == "string" and not f.list]
        held = []
        for name in NAMING:
            if name in text:
                held.append(quote(name))
            elif name not in schema.fields:
                value = f"(_rest -> '$.\"{name}\"')"
                held.append(f"(CASE WHEN json_type({value}) = 'VARCHAR' THEN {value} ->> '$' END)")
        held += [quote(n) for n in text[:1] if n not in NAMING]
        if not held:
            return "NULL"
        texts = ", ".join(f"nullif(trim({h}), '')" for h in held)
        return f"left(coalesce({texts}), {NAME_CHARS})"

    @on_pool
    def row_names(self, workspace: str, table: str, ids: Sequence[str]) -> list[dict[str, Any]]:
        """The name of each of these rows that is there, as ``{id, name}`` (name null for one with none), by id: one
        read by the id index, however long the table's texts."""
        if not self._has(workspace, table) or not ids:
            return []
        name = self._name_sql(self._schema(workspace, table))
        return self._query(f"SELECT id, {name} AS name FROM {row_type(workspace, table)} WHERE id = ANY($ids) "
                           "ORDER BY id", {"ids": list(dict.fromkeys(ids))})

    @on_long_pool
    def pick_rows(self, workspace: str, table: str, text: str | None, limit: int) -> list[dict[str, Any]]:
        """Up to ``limit`` rows whose id or name holds ``text`` (ignoring case; every row for none), as ``{id, name}``,
        by name, case aside (those without one last), then id: what a picker offers. A scan of the table, so a long
        call."""
        if not self._has(workspace, table):
            return []
        name = self._name_sql(self._schema(workspace, table))
        where = Where().like([f"concat_ws(' ', id, {name})"], (text or "").strip())
        return self._query(f"SELECT id, {name} AS name FROM {row_type(workspace, table)}{where} "
                           "ORDER BY lower(name) NULLS LAST, id LIMIT $_limit", {**where.params, "_limit": limit})

    @on_long_pool
    def referrer_counts(self, workspace: str, table: str, ids: Sequence[str]) -> list[dict[str, Any]]:
        """For each ref field of the workspace naming ``table`` (by its table, then its name): ``{table, field,
        counts}``, how many of its rows name each of these ids (an id none name is left out). A row whose list names
        an id twice counts once. A scan of each referring table, so a long call."""
        ids = list(dict.fromkeys(ids))
        found = []
        for other, f in sorted(self._referrers(workspace, table), key=lambda r: (r[0], r[1].name)):
            counts: dict[str, int] = {}
            if ids:
                col, t = quote(f.name), row_type(workspace, other)
                # A list's ids unnested first, then kept: a filter on the list before (list_has_any) costs more with
                # every id asked for.
                named = (f"(SELECT unnest(list_distinct({col})) AS named FROM {t})" if f.list
                         else f"(SELECT {col} AS named FROM {t} WHERE {col} = ANY($ids))")
                counts = {r["named"]: r["n"] for r in self._query(
                    f"SELECT named, count(*) AS n FROM {named} WHERE named = ANY($ids) GROUP BY named", {"ids": ids})}
            found.append({"table": other, "field": f.name, "counts": counts})
        return found
