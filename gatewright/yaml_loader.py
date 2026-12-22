# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
"""Reading YAML safely. Every config file (pipeline, jobs, baseline) goes through here.

A pipeline file can come from someone else (`gatewright run -f FILE`, a shared folder, a git checkout), so besides
PyYAML's safe loading (no tags that create Python objects):

  * a file has a size limit, and aliases can't multiply a small file into gigabytes ("billion laughs")
  * a value that contains itself, or nesting without end, is an error instead of a crash
  * a key written twice is an error: YAML would silently use the last one, so a gate or a rule could vanish

Every problem is a yaml.YAMLError, with the line where it is known.
"""

from __future__ import annotations

import re

import yaml

MAX_TEXT = 1024 * 1024     # characters in one config file
MAX_EXTRA = 100_000        # values that aliases may add to a file

_MERGE = "tag:yaml.org,2002:merge"


class YAMLLoader(yaml.SafeLoader):
    """Safe YAML loader with YAML 1.2 booleans: only true/false are booleans.

    YAML 1.1 (PyYAML's default) also turns on/off/yes/no into booleans, so a key
    written `on:` (as in `notify: on: [...]`) would silently become `True:`."""


YAMLLoader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:bool"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
for _first in "tTfF":
    YAMLLoader.yaml_implicit_resolvers.setdefault(_first, []).insert(
        0, ("tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")))


def _fail(node: yaml.Node, problem: str) -> None:
    raise yaml.MarkedYAMLError(problem=problem, problem_mark=node.start_mark)


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.MappingNode):
        return [part for pair in node.value for part in pair]
    return node.value if isinstance(node, yaml.SequenceNode) else []


def _check_keys(node: yaml.MappingNode) -> None:
    seen: dict[tuple[str, str], int] = {}
    for key, _ in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.tag == _MERGE:
            continue
        name = (key.tag, key.value)
        if name in seen:
            _fail(key, f"the key '{key.value}' is written twice (first on line {seen[name]}); keep one of them")
        seen[name] = key.start_mark.line + 1


def _check(root: yaml.Node) -> None:
    """Refuse loops, alias bombs and double keys before anything is built from the nodes."""
    size: dict[int, int] = {}      # node -> number of values it stands for, aliases written out
    inside: set[int] = set()       # nodes that are being visited: meeting one again is a loop
    todo = [(root, False)]
    while todo:
        node, visited = todo.pop()
        if visited:
            inside.discard(id(node))
            size[id(node)] = 1 + sum(size[id(c)] for c in _children(node))
            if size[id(node)] > MAX_EXTRA + len(size):
                _fail(node, "aliases (*name) make this file too large")
        elif id(node) in inside:
            _fail(node, "this value contains itself (an alias inside its own anchor)")
        elif id(node) not in size:
            if isinstance(node, yaml.MappingNode):
                _check_keys(node)
            inside.add(id(node))
            todo.append((node, True))
            todo.extend((c, False) for c in _children(node))


def load_yaml_nodes(text: str, limit: int = MAX_TEXT):
    """(the data, its YAML nodes for `line_of`). Raises yaml.YAMLError."""
    if len(text) > limit:
        raise yaml.YAMLError(f"the file is larger than {limit // 1024} KB")
    try:
        loader = YAMLLoader(text)
        try:
            node = loader.get_single_node()
            if node is None:
                return None, None
            _check(node)
            return loader.construct_document(node), node
        finally:
            loader.dispose()
    except RecursionError:
        raise yaml.YAMLError("the values are nested too deeply") from None
    except ValueError as e:      # e.g. 2026-13-45 looks like a date, but isn't one
        raise yaml.YAMLError(f"a value can't be read: {e}") from None


def load_yaml_text(text: str, limit: int = MAX_TEXT):
    """Parse YAML the way all Gatewright config files are parsed."""
    return load_yaml_nodes(text, limit)[0]


def line_of(node: yaml.Node | None, path) -> int:
    """The line of `path` (keys and list positions) in a file, or of the closest part that exists. 0: unknown."""
    if node is None:
        return 0
    line = node.start_mark.line + 1
    for part in path:
        if isinstance(node, yaml.MappingNode):
            found = next(((k, v) for k, v in node.value if k.value == str(part)), None)
            if found is None:       # e.g. merged in with `<<`
                break
            line, node = found[0].start_mark.line + 1, found[1]
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int) and part < len(node.value):
            node = node.value[part]
            line = node.start_mark.line + 1
        else:
            break
    return line
