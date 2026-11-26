"""Generate a Vyasa .kg folder from a Jupyter notebook's functions, classes, imports, and calls.

Usage: python scripts/notebook_kg.py NOTEBOOK.ipynb [-o OUT.kg]

>>> src = "import numpy as np\\nfrom os import path\\ndef f(x):\\n    return np.mean(path.join(x))\\nf(1)"
>>> t = parse([src]); g = Graph(); g.load(t); g.link(t)
>>> sorted((a, b) for a, b in g.edges)
[('cell-1', 'def-f'), ('def-f', 'imp-numpy-mean'), ('def-f', 'imp-os-path-join')]
"""
import argparse, ast, json, re
from pathlib import Path


def slug(text): return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def first_line(node):
    doc = ast.get_docstring(node) or ""
    return doc.strip().splitlines()[0] if doc.strip() else ""


def code_cells(nb_path):
    """Return code-cell sources with IPython magics and shell lines removed."""
    cells = json.loads(Path(nb_path).read_text())["cells"]
    keep = lambda line: not line.lstrip().startswith(("%", "!"))
    srcs = ["".join(c["source"]) for c in cells if c["cell_type"] == "code"]
    return ["" if s.lstrip().startswith("%%") else "\n".join(filter(keep, s.splitlines())) for s in srcs]


def parse(cells):
    """(cell number, AST) for each code cell that parses."""
    trees = []
    for i, src in enumerate(cells, 1):
        try: trees.append((i, ast.parse(src)))
        except SyntaxError: print(f"skip cell {i}: syntax error")
    return trees


def dotted(node):
    """`a.b.c` for a Name/Attribute chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute): parts.append(node.attr); node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else None


class Graph:
    def __init__(self):
        self.nodes = {}      # id -> dict(label, parent, attrs)
        self.aliases = {}    # local name -> fully qualified import target
        self.defined = {}    # local name ("f", "C", "C.m") -> node id
        self.edges = {}      # (src, dst) -> call count

    def add(self, nid, label, parent=None, **attrs):
        self.nodes.setdefault(nid, {"label": label, "parent": parent, "attrs": attrs})
        return nid

    def imported(self, qualname):
        """Node for an imported symbol, nested under its top-level module."""
        top = qualname.split(".")[0]
        self.add("imported", "Imported")
        mod = self.add(f"imp-{slug(top)}", top, "imported", origin="imported", kind="module")
        return mod if qualname == top else self.add(f"imp-{slug(qualname)}", qualname, mod, origin="imported", kind="symbol")

    def load(self, trees):
        """Pass 1: record imports and definitions per cell."""
        for i, tree in trees:
            for st in tree.body:
                if isinstance(st, ast.Import):
                    for a in st.names: self.aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                elif isinstance(st, ast.ImportFrom) and st.module:
                    for a in st.names: self.aliases[a.asname or a.name] = f"{st.module}.{a.name}"
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    self.define(st, i)

    def define(self, st, cell, owner=None):
        self.add("defined", "Defined in notebook")
        kind = "class" if isinstance(st, ast.ClassDef) else "method" if owner else "function"
        name = f"{owner}.{st.name}" if owner else st.name
        nid = self.add(f"def-{slug(name)}", st.name, f"def-{slug(owner)}" if owner else "defined",
                       origin="defined", kind=kind, cell=cell, description=first_line(st))
        self.defined[name] = nid
        for sub in st.body if kind == "class" else []:
            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)): self.define(sub, cell, st.name)

    def resolve(self, func, owner):
        """Map a call target to a node id, or None for builtins and unknown names."""
        name = dotted(func)
        if not name: return None
        head, _, rest = name.partition(".")
        if head == "self" and owner and f"{owner}.{rest}" in self.defined: return self.defined[f"{owner}.{rest}"]
        if name in self.defined: return self.defined[name]
        if head in self.aliases: return self.imported(".".join(filter(None, [self.aliases[head], rest])))
        return None

    def calls(self, src, body, owner=None):
        for node in ast.walk(ast.Module(body=body, type_ignores=[])):
            dst = isinstance(node, ast.Call) and self.resolve(node.func, owner)
            if dst and dst != src: self.edges[(src, dst)] = self.edges.get((src, dst), 0) + 1

    def link(self, trees):
        """Pass 2: add a call edge for each resolved call, from its function, method, or cell."""
        for i, tree in trees:
            loose = []
            for st in tree.body:
                if isinstance(st, ast.ClassDef):
                    for m in st.body:
                        if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)): self.calls(self.defined[f"{st.name}.{m.name}"], m.body, st.name)
                elif isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)): self.calls(self.defined[st.name], st.body)
                elif not isinstance(st, (ast.Import, ast.ImportFrom)): loose.append(st)
            before = len(self.edges)
            self.calls(f"cell-{i}", loose)
            if len(self.edges) > before:
                self.add("cells", "Notebook cells"); self.add(f"cell-{i}", f"Cell {i}", "cells", origin="cell", kind="cell", cell=i)

    def node_lines(self, parent=None, depth=0):
        for nid, n in self.nodes.items():
            if n["parent"] != parent: continue
            yield "\t" * depth + f"{nid}: {n['label']}"
            yield from ("\t" * (depth + 1) + f"{k}={v}" for k, v in n["attrs"].items() if v != "")
            yield from self.node_lines(nid, depth + 1)


def write_kg(g, out, title):
    out.mkdir(parents=True, exist_ok=True)
    (out / "kg.nodes").write_text("\n".join(g.node_lines()) + "\n")
    (out / "kg.edges").write_text("".join(f"e{i}: {a} -> {b} calls count={n}\n" for i, ((a, b), n) in enumerate(g.edges.items(), 1)))
    (out / "kg.schema").write_text(f"""@graph id={slug(title)} title="{title} call graph"
color_by=origin
hover_attrs=kind,origin,cell,count,description
default_open_depth=2

@sources
nodes=kg.nodes
base:
\tedges=kg.edges

@relations
calls color=relation.calls

@views
calls:
\tsource=base
\tcolor_by=origin
""")


def main():
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("notebook"); ap.add_argument("-o", "--out")
    args = ap.parse_args()
    cells, nb = code_cells(args.notebook), Path(args.notebook)
    t = parse(cells); g = Graph(); g.load(t); g.link(t)
    out = Path(args.out or nb.with_suffix(".kg"))
    write_kg(g, out, nb.stem)
    print(f"{out}: {len(g.nodes)} nodes, {len(g.edges)} edges")


if __name__ == "__main__": main()
