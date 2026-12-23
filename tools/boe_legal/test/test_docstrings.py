"""Open WebUI docstring and frontmatter contract tests (offline)."""

import inspect
import re

import boe_legal


def parse_description(docstring: str | None) -> str:
    """Mirror of open-webui ``parse_description`` (v0.10.2)."""
    if not docstring:
        return ""
    lines = [line.strip() for line in docstring.strip().split("\n")]
    description_lines: list[str] = []
    for line in lines:
        if re.match(r":param", line) or re.match(r":return", line):
            break
        description_lines.append(line)
    return "\n".join(description_lines)


def parse_docstring(docstring: str | None) -> dict[str, str]:
    """Mirror of open-webui ``parse_docstring`` (v0.10.2)."""
    if not docstring:
        return {}
    param_pattern = re.compile(r":param (\w+):\s*(.+)")
    param_descriptions: dict[str, str] = {}
    for line in docstring.splitlines():
        match = param_pattern.match(line.strip())
        if not match:
            continue
        name, description = match.groups()
        if name.startswith("__"):
            continue
        param_descriptions[name] = description
    return param_descriptions


def public_functions(cls) -> list:
    return [
        getattr(cls, name)
        for name in dir(cls)
        if callable(getattr(cls, name))
        and not name.startswith("_")
        and not inspect.isclass(getattr(cls, name))
    ]


def signature_params(func) -> set[str]:
    return {n for n in inspect.signature(func).parameters if n not in ("self",)}


def test_module_frontmatter():
    doc = boe_legal.__doc__ or ""
    assert doc.lstrip().startswith("title: BOE Legal")
    for field in ("id: boe_legal", "author:", "description:", "version:", "licence: MIT"):
        assert field in doc, field
    assert "requirements: httpx" in doc
    assert re.search(r"^version: \d+\.\d+\.\d+$", doc, re.MULTILINE)


def test_the_agent_facing_methods_exist():
    names = {f.__name__ for f in public_functions(boe_legal.Tools)}
    assert {"boe_search", "boe_get_article", "boe_get_toc", "boe_search_norms", "boe_refresh_index"} <= names


def test_every_public_method_documents_exactly_its_params():
    for func in public_functions(boe_legal.Tools):
        doc = inspect.getdoc(func) or ""
        parsed = parse_docstring(doc)
        expected = {n for n in signature_params(func) if not n.startswith("__")}
        assert set(parsed) == expected, (
            f"{func.__name__}: documented {sorted(parsed)} != expected {sorted(expected)}"
        )


def test_param_descriptions_are_single_line():
    directive = re.compile(r":(param|return|type|raises|note)\b")
    for func in public_functions(boe_legal.Tools):
        doc = inspect.getdoc(func) or ""
        lines = [line.strip() for line in doc.splitlines()]
        for idx, line in enumerate(lines):
            if re.match(r":param \w+:", line):
                assert parse_docstring(line), f"{func.__name__}: unparsable param line"
                next_line = lines[idx + 1] if idx + 1 < len(lines) else ""
                assert directive.match(next_line) or not next_line, (
                    f"{func.__name__}: continuation line after {line!r}: {next_line!r}"
                )


def test_descriptions_are_non_empty_and_free_of_param_leaks():
    for func in public_functions(boe_legal.Tools):
        doc = inspect.getdoc(func) or ""
        description = parse_description(doc)
        assert description.strip(), f"{func.__name__}: empty description"
        assert ":param" not in description
