"""Convert SQL DDL into a Vyasa ER pack: one top-level pack of subject areas, each opening its own pack of tables.

Usage: vyasa sql-kg SCHEMA.sql [MORE.sql ...] -o OUT.kg [--title T] [--module NAME=REGEX ...] [--exclude REGEX ...]

It reads CREATE TABLE, inline PRIMARY KEY / REFERENCES / UNIQUE, and
ALTER TABLE ... ADD [CONSTRAINT n] PRIMARY KEY | UNIQUE | FOREIGN KEY.

>>> s = parse_sql(["CREATE TABLE a (id SERIAL PRIMARY KEY, name TEXT NOT NULL);",
...                "CREATE TABLE a_alias (id INT, a INT NOT NULL REFERENCES a(id), PRIMARY KEY (id));"])
>>> sorted(s.tables), s.tables['a_alias'].pk, s.fks[0][:4]
(['a', 'a_alias'], ['id'], ('a_alias', ['a'], 'a', ['id']))
>>> assign_modules(s, [])
{'a': 'a', 'a_alias': 'a'}
"""
import argparse, re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

TYPE_STOP = {"NOT", "NULL", "DEFAULT", "PRIMARY", "UNIQUE", "REFERENCES", "CHECK", "CONSTRAINT", "COLLATE", "GENERATED"}
TABLE_CONSTRAINT = re.compile(r"^(CONSTRAINT\s+\S+\s+)?(PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK|EXCLUDE)\b", re.I)


@dataclass
class Table:
    name: str
    columns: dict = field(default_factory=dict)   # name -> {"type", "not_null"}
    pk: list = field(default_factory=list)
    unique: list = field(default_factory=list)     # list of column lists


@dataclass
class Schema:
    tables: dict = field(default_factory=dict)
    fks: list = field(default_factory=list)         # (table, cols, ref_table, ref_cols, name)


def bare(name):
    """`"musicbrainz"."artist"` -> `artist`.

    >>> bare('"mb"."Artist"')
    'Artist'
    """
    return name.strip().split(".")[-1].strip('"`[]')


def cols(text):
    return [bare(c) for c in text.split(",") if c.strip()]


def strip_comments(sql):
    return re.sub(r"/\*.*?\*/", " ", re.sub(r"--[^\n]*", "", sql), flags=re.S)


def split_top(body):
    """Split on commas outside parentheses and quotes."""
    parts, depth, cur, quote = [], 0, [], ""
    for ch in body:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip()); cur = []; continue
        cur.append(ch)
    return [p for p in [*parts, "".join(cur).strip()] if p]


def table_constraint(schema, table, item):
    """Apply one PRIMARY KEY / UNIQUE / FOREIGN KEY clause to `table`."""
    name = re.match(r"CONSTRAINT\s+(\S+)", item, re.I)
    if m := re.search(r"PRIMARY\s+KEY\s*\(([^)]*)\)", item, re.I):
        schema.tables[table].pk = cols(m[1])
    elif m := re.search(r"FOREIGN\s+KEY\s*\(([^)]*)\)\s*REFERENCES\s+([\w.\"]+)\s*\(([^)]*)\)", item, re.I):
        schema.fks.append((table, cols(m[1]), bare(m[2]), cols(m[3]), name[1] if name else ""))
    elif m := re.search(r"UNIQUE\s*\(([^)]*)\)", item, re.I):
        schema.tables[table].unique.append(cols(m[1]))


def column(schema, table, item):
    name, _, rest = item.partition(" ")
    words = rest.split()
    type_words = []
    for w in words:
        if w.upper() in TYPE_STOP: break
        type_words.append(w)
    col = bare(name)
    schema.tables[table].columns[col] = {"type": " ".join(type_words), "not_null": bool(re.search(r"\bNOT\s+NULL\b", rest, re.I))}
    if re.search(r"\bPRIMARY\s+KEY\b", rest, re.I):
        schema.tables[table].pk = [col]
        schema.tables[table].columns[col]["not_null"] = True
    if re.search(r"\bUNIQUE\b", rest, re.I):
        schema.tables[table].unique.append([col])
    if m := re.search(r"\bREFERENCES\s+([\w.\"]+)\s*(?:\(([^)]*)\))?", rest, re.I):
        schema.fks.append((table, [col], bare(m[1]), cols(m[2] or "id"), ""))


def parse_sql(texts):
    schema = Schema()
    sql = strip_comments("\n".join(texts))
    for m in re.finditer(r"CREATE\s+(?:UNLOGGED\s+|TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.\"]+)\s*\(", sql, re.I):
        depth, i = 1, m.end()
        while depth and i < len(sql):
            depth += {"(": 1, ")": -1}.get(sql[i], 0); i += 1
        table = bare(m[1])
        schema.tables[table] = Table(table)
        for item in split_top(sql[m.end():i - 1]):
            (table_constraint if TABLE_CONSTRAINT.match(item) else column)(schema, table, item)
    for m in re.finditer(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\w.\"]+)\s+ADD\s+(.*?);", sql, re.I | re.S):
        if bare(m[1]) in schema.tables:
            table_constraint(schema, bare(m[1]), " ".join(m[2].split()))
    schema.fks = [fk for fk in schema.fks if fk[0] in schema.tables and fk[2] in schema.tables]
    return schema


def assign_modules(schema, rules):
    """Subject area per table.

    1. A `--module NAME=REGEX` rule wins, first match first.
    2. Else a table joins the root of its longest table-name prefix: `artist_alias_type` -> `artist`.
    3. A root left with one table joins the area it links to most, out-links first.
    """
    names = set(schema.tables)
    def root(t):
        parts = t.split("_")
        for n in range(len(parts) - 1, 0, -1):
            if "_".join(parts[:n]) in names: return root("_".join(parts[:n]))
        return t
    module = {}
    for t in sorted(names):
        hit = next((name for name, rx in rules if re.search(rx, t)), None)
        module[t] = hit or root(t)
    fixed = {t for t in names if any(re.search(rx, t) for _, rx in rules)}
    for _ in range(3):
        sizes = Counter(module.values())
        for t in sorted(names - fixed):
            if sizes[module[t]] > 1: continue
            out = Counter(module[r] for s, _, r, _, _ in schema.fks if s == t and module[r] != module[t])
            inn = Counter(module[s] for s, _, r, _, _ in schema.fks if r == t and module[s] != module[t])
            pick = (out or inn).most_common(1)
            if pick:
                sizes[module[t]] -= 1; module[t] = pick[0][0]; sizes[module[t]] += 1
    return module


def cid(table, col): return f"{table}--{col}"


def kg_line(key, value): return f"{key}={' '.join(str(value).split())}"


def fk_ends(schema, table, fk_cols, ref_table):
    """(source_end, target_end, identifying) for one foreign key.

    >>> s = parse_sql(["CREATE TABLE p (id INT PRIMARY KEY); CREATE TABLE c (id INT PRIMARY KEY, p INT REFERENCES p(id));"])
    >>> fk_ends(s, 'c', ['p'], 'p')
    ('zero_many', 'zero_one', False)
    """
    t = schema.tables[table]
    one_row = sorted(fk_cols) == sorted(t.pk) or any(sorted(u) == sorted(fk_cols) for u in t.unique)
    mandatory = all(t.columns.get(c, {}).get("not_null") or c in t.pk for c in fk_cols)
    return ("zero_one" if one_row else "zero_many", "one" if mandatory else "zero_one", set(fk_cols) <= set(t.pk))


def table_block(schema, table, fk_cols, only=None, **attrs):
    t = schema.tables[table]
    kind = "AssociativeEntity" if t.pk and set(t.pk) <= fk_cols and len(t.pk) > 1 else "Entity"
    lines = [f"{table}: {table}", f"\tkind={attrs.pop('kind', kind)}"]
    lines += [f"\t{kg_line(k, v)}" for k, v in attrs.items()]
    for col, meta in t.columns.items():
        if only is not None and col not in only: continue
        ckind = "PrimaryKey" if col in t.pk else "ForeignKey" if col in fk_cols else "Column"
        lines += [f"\t{cid(table, col)}: {col}", f"\t\tkind={ckind}"]
        if meta["type"]: lines.append(f"\t\t{kg_line('type', meta['type'])}")
        if not meta["not_null"] and col not in t.pk: lines.append("\t\tnullable=true")
    return lines


SCHEMA_TEMPLATE = """@graph id={gid} title="{title}"
hover_attrs={hover}
default_open_depth={depth}
color_by=kind

@sources
nodes={stem}.nodes
attrs=kg.attrs
base:
\tedges={stem}.edges
palette=kg.palette
"""

PALETTE = """{
  "node_color_palettes": {
    "kind": {
      "Module": "#2563eb", "Entity": "#2563eb", "AssociativeEntity": "#0891b2", "External": "#94a3b8", "ExternalArea": "#cbd5e1",
      "PrimaryKey": "#ca8a04", "ForeignKey": "#db2777", "Column": "#64748b"
    }
  }
}
"""


def slug(text): return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def write_pack(schema, module, out, title):
    out.mkdir(parents=True, exist_ok=True)
    (out / "kg.palette").write_text(PALETTE)
    (out / "kg.attrs").write_text("@node_attrs\n")
    fk_cols = defaultdict(set)
    for s, c, _, _, _ in schema.fks: fk_cols[s].update(c)
    by_module = defaultdict(list)
    for t, m in module.items(): by_module[m].append(t)
    for m, tables in sorted(by_module.items()):
        stem = f"{slug(m)}.kg"
        nodes, edges, stubs, callers = [], [], defaultdict(set), defaultdict(list)
        for t in sorted(tables): nodes += table_block(schema, t, fk_cols[t])
        for n, (s, c, r, rc, name) in enumerate(schema.fks):
            if module[s] != m:
                # Many areas point INTO a shared table; one node per calling area keeps the pack readable.
                if module[r] == m: callers[(module[s], cid(r, rc[0]))].append(s)
                continue
            if module[r] != m: stubs[r].update(rc)
            src, dst, ident = fk_ends(schema, s, c, r)
            example = f"{s}({', '.join(c)}) references {r}({', '.join(rc)})"
            edges += [f"fk{n}: {cid(s, c[0])} -> {cid(r, rc[0])} references source_end={src} target_end={dst}" + ("" if ident else " dashed=true"),
                      f"\t{kg_line('example', example)}"]
            if name: edges.append(f"\t{kg_line('constraint', name)}")
        for t, keep in sorted(stubs.items()):
            nodes += table_block(schema, t, fk_cols[t], only=keep, kind="External", area=module[t],
                                 internals=f"{slug(module[t])}.kg.schema",
                                 description=f"Lives in the {module[t]} area. Open its internals to see that area.")
        for area in sorted({a for a, _ in callers}):
            nodes += [f"from-{slug(area)}: {area} area", "\tkind=ExternalArea", f"\tinternals={slug(area)}.kg.schema",
                      f"\t{kg_line('description', f'Tables in the {area} area that reference this area.')}"]
        for n, ((area, target), refs) in enumerate(sorted(callers.items())):
            edges += [f"in{n}: from-{slug(area)} -> {target} references source_end=zero_many target_end=none dashed=true",
                      f"\tforeign_keys={len(refs)}", f"\t{kg_line('example', ', '.join(sorted(set(refs))))}"]
        (out / f"{stem}.nodes").write_text("\n".join(nodes) + "\n")
        (out / f"{stem}.edges").write_text("\n".join(edges) + "\n")
        (out / f"{stem}.schema").write_text(SCHEMA_TEMPLATE.format(
            gid=slug(f"{title} {m}"), title=f"{title}: {m}", hover="type,example,description", depth=1, stem=stem))
    links = Counter((module[s], module[r]) for s, _, r, _, _ in schema.fks if module[s] != module[r])
    nodes = []
    for m, tables in sorted(by_module.items()):
        nodes += [f"{slug(m)}: {m}", "\tkind=Module", f"\ttables={len(tables)}", f"\tinternals={slug(m)}.kg.schema",
                  f"\t{kg_line('description', ', '.join(sorted(tables)))}"]
    edges = []
    for n, ((a, b), count) in enumerate(sorted(links.items())):
        edges += [f"m{n}: {slug(a)} -> {slug(b)} references", f"\tforeign_keys={count}"]
    (out / "kg.nodes").write_text("\n".join(nodes) + "\n")
    (out / "kg.edges").write_text("\n".join(edges) + "\n")
    (out / "kg.schema").write_text(SCHEMA_TEMPLATE.format(
        gid=slug(title), title=title, hover="tables,description,foreign_keys", depth=1, stem="kg"))
    return by_module, links


def sql_kg_command(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="vyasa sql-kg", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("sql", nargs="+", type=Path)
    ap.add_argument("-o", "--out", type=Path, required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--module", action="append", default=[], metavar="NAME=REGEX")
    ap.add_argument("--exclude", action="append", default=[], metavar="REGEX")
    a = ap.parse_args(argv)
    schema = parse_sql([p.read_text() for p in a.sql])
    for t in [t for t in schema.tables if any(re.search(rx, t) for rx in a.exclude)]: del schema.tables[t]
    schema.fks = [fk for fk in schema.fks if fk[0] in schema.tables and fk[2] in schema.tables]
    rules = [tuple(r.split("=", 1)) for r in a.module]
    by_module, links = write_pack(schema, assign_modules(schema, rules), a.out, a.title or a.out.stem)
    print(f"{len(schema.tables)} tables, {len(schema.fks)} foreign keys, {len(by_module)} areas, {len(links)} area links -> {a.out}")
    return 0
