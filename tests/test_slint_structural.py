from __future__ import annotations

import difflib
import json
import subprocess

import pytest
from tree_sitter import Parser

from semantic_code_review import structural
from semantic_code_review.augment import tools
from semantic_code_review.augment.schemas import AnnotatedDiff, PRInfo, lift_file
from semantic_code_review.format.parse import parse_raw_diff
from semantic_code_review.structural import parse, references
from semantic_code_review.viewer import build_json
from semantic_code_review.viewer.build_json import build_viewer_json
from tests.test_symbol_context import context_file


def slint_delta(base, head):
    return structural.diff_file(
        "sample.slint",
        structural.outline_symbols(base, "slint"),
        structural.outline_symbols(head, "slint"),
        base_src=base,
        head_src=head,
    )


@pytest.mark.parametrize("path", ["main.slint", "ui/main.slint"])
def test_slint_language_and_grammar(path):
    assert structural.language_for_path(path) == "slint"
    language, _ = parse._load("slint")
    assert not Parser(language).parse(b"component Main inherits Window {}").root_node.has_error


@pytest.mark.parametrize(
    ("source", "kind", "name", "signature"),
    [
        ("component Main inherits Window {}", "component", "Main", "component Main inherits Window"),
        ("global Values {}", "global", "Values", "global Values"),
        ("interface Read {}", "interface", "Read", "interface Read"),
        ("struct Value { number: int }", "struct", "Value", "struct Value"),
        ("enum Choice { First, Second }", "enum", "Choice", "enum Choice"),
    ],
)
def test_slint_declarations(source, kind, name, signature):
    symbols = structural.outline_symbols(source, "slint")
    assert [(symbol.kind, symbol.name, symbol.signature) for symbol in symbols] == [(kind, name, signature)]


def test_slint_members_elements_and_wrappers():
    source = """@rust-attr(derive(Clone))
export component Main inherits Window {
    in property <int> some-value: 1;
    callback clicked(int);
    clicked(value) => { root.some-value = value; }
    changed some-value => { debug(root.some-value); }
    public function read-value() -> int { return some-value; }
    named := Rectangle { property <int> count: 1; }
    Rectangle {}
    Rectangle {}
    if root.some-value > 0 : Text { text: "value"; }
    for value in [1, 2] : Text { text: "value"; }
}
interface Read {
    function read-value() -> int;
}
"""
    symbols = structural.outline_symbols(source, "slint")
    definitions = structural.flatten(symbols)
    assert len(definitions) == 14
    assert list(definitions) == [
        "Main",
        "Main.some-value",
        "Main.clicked",
        "Main.clicked =>",
        "Main.changed some-value =>",
        "Main.read-value",
        "Main.named",
        "Main.named.count",
        "Main.<Rectangle>#1",
        "Main.<Rectangle>#2",
        "Main.<Text>#1",
        "Main.<Text>#2",
        "Read",
        "Read.read-value",
    ]
    assert symbols[0].range.start_line == 2
    assert symbols[0].context_range.start_line == 1
    assert definitions["Main.<Text>#1"].signature == "Text"
    assert definitions["Main.read-value"].signature == "public function read-value() -> int"
    assert "context_parent" not in structural.symbols_to_json(symbols)


@pytest.mark.parametrize(
    ("original", "replacement", "name", "start", "end"),
    [
        ("some-value: 1", "some-value: 2", "Main", 1, 14),
        ("nested-value: 1", "nested-value: 2", "Main.named", 3, 6),
        ("return 1", "return 2", "Main.compute", 7, 9),
        ("debug(1)", "debug(2)", "Main.clicked =>", 10, 12),
    ],
)
def test_slint_expands_owner_or_full_function(tmp_path, original, replacement, name, start, end):
    base = """component Main inherits Window {
    property <int> some-value: 1;
    named := Rectangle {
        property <int> nested-value: 1;
        width: 20px;
    }
    function compute() -> int {
        return 1;
    }
    clicked => {
        debug(1);
    }
    height: 100px;
}
"""
    file = context_file(tmp_path, base, base.replace(original, replacement), "sample.slint")
    expected = [{"start": start, "end": end, "name": name}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


@pytest.mark.parametrize("header", ["if root.enabled :", "for value in [1, 2] :"])
def test_slint_element_context_keeps_conditional_header(tmp_path, header):
    base = f"""component Main inherits Window {{
    property <bool> enabled: true;
    {header}
    Text {{
        text: "before";
    }}
}}
"""
    file = context_file(tmp_path, base, base.replace('"before"', '"after"'), "sample.slint")
    for side in ("old", "new"):
        assert file["symbol_context"]["H0_0"][side] == [{"start": 3, "end": 6, "name": "Main.<Text>#1"}]


def test_slint_references_accept_hyphens_and_exclude_strings_and_definitions():
    source = """component Main inherits Window {
    property <int> some-value: 1;
    function read-value() -> int { return root.some-value; }
    Text { text: "some-value read-value()"; }
    width: read-value() * 1px;
}
"""
    for name, line in [("some-value", 3), ("read-value", 5)]:
        assert [reference.line for reference in references.references(source, "sample.slint", name)] == [line]
    assert references.references(source, "sample.slint", "value") == []


def test_slint_anonymous_insertion_does_not_claim_same_ordinal_identity():
    base = 'component Main {\n    Text { text: "one"; }\n    Text { text: "two"; }\n}\n'
    head = base.replace('    Text { text: "one"; }\n', '    Text { text: "new"; }\n    Text { text: "one"; }\n')
    delta = slint_delta(base, head)
    assert [symbol.name for symbol in delta.added] == ["<Text>#1"]
    assert delta.removed == []
    assert [symbol.name for symbol in delta.moved] == ["<Text>#2", "<Text>#3"]
    assert [symbol.name for symbol in delta.modified] == ["Main"]


@pytest.mark.parametrize("operation", ["insert", "delete", "unrelated"])
def test_slint_identical_anonymous_siblings_have_conservative_deltas(operation):
    base = "component Main {\n    width: 1px;\n    Text {}\n    Text {}\n}\n"
    if operation == "insert":
        head = base.replace("    Text {}\n", "    Text {}\n    Text {}\n", 1)
    elif operation == "delete":
        head = base.replace("    Text {}\n", "", 1)
    else:
        head = base.replace("width: 1px", "width: 2px")
    delta = slint_delta(base, head)
    assert len(delta.added) == (1 if operation == "insert" else 0)
    assert len(delta.removed) == (1 if operation == "delete" else 0)
    assert [symbol.name for symbol in delta.modified] == ["Main"]


@pytest.mark.parametrize("operation", ["insert", "delete"])
def test_slint_anonymous_ordinal_does_not_pull_other_image(tmp_path, operation):
    base = """component Main {
    Text {
        text: "first";
    }
    Text {
        text: "second";
    }
}
"""
    removed = '    Text {\n        text: "first";\n    }\n'
    head = base.replace(removed, "")
    if operation == "insert":
        base, head = head, base
    file = context_file(tmp_path, base, head, "sample.slint")
    missing_side = "old" if operation == "insert" else "new"
    assert file["symbol_context"]["H0_0"][missing_side] == []


def test_slint_anonymous_descendants_are_unique_and_unpairable():
    source = """component Main {
    Rectangle { property <int> value: 1; }
    Rectangle { property <int> value: 2; }
}
"""
    definitions = structural.flatten(structural.outline_symbols(source, "slint"))
    assert len(definitions) == 5
    for name in ["Main.<Rectangle>#1.value", "Main.<Rectangle>#2.value"]:
        assert not definitions[name].pair_by_name


@pytest.mark.parametrize("prefix", ["export\n", "@rust-attr(derive(Clone))\nexport\n"])
def test_slint_edited_wrappers_expand_definition(tmp_path, prefix):
    base = prefix + "component Main inherits Window {\n    width: 10px;\n}\n"
    head = base.replace("export", "export ").replace("Clone", "Debug")
    file = context_file(tmp_path, base, head, "sample.slint")
    expected = [{"start": 1, "end": len(base.splitlines()), "name": "Main"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


def test_slint_edited_conditional_header_keeps_element(tmp_path):
    base = 'component Main {\n    if true :\n    Text {\n        text: "value";\n    }\n}\n'
    file = context_file(tmp_path, base, base.replace("if true", "if false"), "sample.slint")
    expected = [{"start": 2, "end": 5, "name": "Main.<Text>#1"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


def test_slint_agent_tools_sidebar_and_folds(tmp_path):
    base = """export component Main inherits Window {
    property <int> some-value: 1;
    function read-value() -> int {
        return some-value;
    }
}
"""
    head = base.replace("return some-value", "return some-value + 1")
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "sample.slint").write_text(base)
    for arguments in [
        ["init", "-q"],
        ["add", "sample.slint"],
        ["-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-qm", "base"],
    ]:
        subprocess.run(["git", *arguments], cwd=repository, check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repository, text=True).strip()
    (repository / "sample.slint").write_text(head)
    repo_tools = tools.RepoTools(head_worktree=repository, repo_git=repository, base_sha=base_sha, head_sha=base_sha)
    outline = json.loads(tools.mcp_dispatch(repo_tools, "outline", {"path": "sample.slint"}))
    assert outline[0]["name"] == "Main"
    symbol = json.loads(tools.mcp_dispatch(repo_tools, "symbol_at", {"path": "sample.slint", "line": 4}))
    assert symbol["qualified_name"] == "Main.read-value"
    delta = json.loads(tools.mcp_dispatch(repo_tools, "changed_symbols", {"path": "sample.slint"}))
    assert [symbol["qualified_name"] for symbol in delta["modified"]] == ["Main", "Main.read-value"]
    assert "function read-value() -> int" in repo_tools.outline_seed("sample.slint")
    file = context_file(tmp_path, base, head, "sample.slint")
    region = next(region for region in file["fold_regions"] if region["qualified_name"] == "Main.read-value")
    assert (region["left_start"], region["left_end"], region["right_start"], region["right_end"]) == (3, 5, 3, 5)
    assert region["has_changes"]
    raw = "diff --git a/sample.slint b/sample.slint\n" + "".join(
        difflib.unified_diff(base.splitlines(True), head.splitlines(True), "a/sample.slint", "b/sample.slint")
    )
    parsed = parse_raw_diff(raw)
    diff = AnnotatedDiff(
        version=parsed.version,
        pr=PRInfo(pr_url="", base_sha="base", head_sha="head", model=""),
        files=[lift_file(parsed_file) for parsed_file in parsed.files],
    )
    data = build_viewer_json(diff, {}, base_dir=tmp_path / "base", head_dir=tmp_path / "head")
    assert [symbol["title"] for symbol in data["symbols"]] == ["Main"]
    assert [symbol["title"] for symbol in data["symbols"][0]["children"]] == ["read-value"]
    assert structural.outline_symbols("fn main() { slint! { component Main {} } }", "rust")[0].children == []


def test_slint_same_line_anonymous_elements_compare_exact_bodies():
    base = 'component Main { Text { text: "one"; } Text { text: "two"; } }'
    head = base.replace('text: "one"', 'text: "changed"')
    delta = slint_delta(base, head)
    assert [symbol.name for symbol in delta.added] == ["<Text>#1"]
    assert [symbol.name for symbol in delta.removed] == ["<Text>#1"]
    assert [symbol.name for symbol in delta.modified] == ["Main"]


def test_slint_inserted_function_blank_separator_does_not_expand_component(tmp_path):
    base = "component Main {\n    function first() {}\n\n    function last() {}\n}\n"
    head = base.replace("    function last", "\n    function inserted() {}\n\n    function last")
    file = context_file(tmp_path, base, head, "sample.slint")
    assert file["symbol_context"]["H0_0"] == {
        "old": [],
        "new": [{"start": 5, "end": 5, "name": "Main.inserted"}],
    }


def test_slint_sidebar_keeps_both_images_of_changed_anonymous_element():
    base = 'component Main {\n    Text { text: "before"; }\n}\n'
    head = 'component Main {\n\n\n\n    Text { text: "after"; }\n}\n'
    base_symbols = structural.outline_symbols(base, "slint")
    head_symbols = structural.outline_symbols(head, "slint")
    delta = slint_delta(base, head)
    blocks = build_json._symbol_tree_blocks(
        "sample.slint", delta, [(5, 5, "H0_1")], [(2, 2, "H0_0")], head_symbols, base_symbols, [0]
    )
    element = blocks[0]["children"][0]
    assert element["rationale"] == "added/removed element in sample.slint"
    assert element["hunk_ids"] == ["H0_0", "H0_1"]


@pytest.mark.parametrize("handler", ["clicked", "changed width"])
@pytest.mark.parametrize("action", ["debug(1);", "{ debug(1); }"])
def test_slint_handler_actions_are_body_changes(handler, action):
    base = f"component Main {{\n    {handler} => {action}\n}}\n"
    head = base.replace("debug(1)", "debug(2)")
    base_symbols = structural.outline_symbols(base, "slint")
    definition = base_symbols[0].children[0]
    assert definition.signature == f"{handler} =>"
    delta = slint_delta(base, head)
    assert [(symbol.name, symbol.reason) for symbol in delta.modified] == [
        ("Main", "body"),
        (f"{handler} =>", "body"),
    ]


@pytest.mark.parametrize(
    ("source", "name", "kind"),
    [
        ("component Main { some-value: 1; }", "some-value", "property"),
        ("component Main { some-callback => {} }", "some-callback", "callback"),
        ("component Main { changed some-value => {} }", "some-value", "property"),
        ('import { Some-Type as Local-Type } from "library.slint";', "Some-Type", "type"),
        ("export { Some-Type as Public-Type }", "Some-Type", "type"),
        ("Main := Some-Type {}", "Some-Type", "type"),
        ("component Main { implement Some-Type <=> target-value; }", "Some-Type", "type"),
        ("component Main { implement Some-Type <=> target-value; }", "target-value", "name"),
    ],
)
def test_slint_references_include_declarative_use_sites(source, name, kind):
    uses = references.references(source, "sample.slint", name)
    assert [(reference.line, reference.kind) for reference in uses] == [(1, kind)]
    assert references.references("", "sample.slint", name) == []
    assert references.references(source, "sample.slint", name.rsplit("-", 1)[-1]) == []


@pytest.mark.parametrize("operation", ["delete", "insert"])
def test_slint_anonymous_descendants_pair_only_with_matched_parent(operation):
    base = """component Main {
    Rectangle { property <int> value: 1; }
    Rectangle { property <int> value: 1; width: 2px; }
}
"""
    head = base.replace("    Rectangle { property <int> value: 1; }\n", "")
    if operation == "insert":
        base, head = head, base
    delta = slint_delta(base, head)
    changes = delta.added if operation == "insert" else delta.removed
    assert [(symbol.kind, symbol.range.start_line) for symbol in changes] == [("element", 2), ("property", 2)]
    assert [(symbol.kind, symbol.range.start_line) for symbol in delta.moved] == [
        ("element", 3 if operation == "insert" else 2),
        ("property", 3 if operation == "insert" else 2),
    ]


def test_slint_anonymous_subtrees_do_not_pair_between_named_components():
    base = """component First {
    Rectangle { property <int> value: 1; }
}
component Second {
}
"""
    head = """component First {
}
component Second {
    Rectangle { property <int> value: 1; }
}
"""
    delta = slint_delta(base, head)
    assert [(symbol.kind, symbol.qualified_name) for symbol in delta.removed] == [
        ("element", "First.<Rectangle>#1"),
        ("property", "First.<Rectangle>#1.value"),
    ]
    assert [(symbol.kind, symbol.qualified_name) for symbol in delta.added] == [
        ("element", "Second.<Rectangle>#1"),
        ("property", "Second.<Rectangle>#1.value"),
    ]
    assert delta.moved == []


@pytest.mark.parametrize("header", ["Some-Choice.First :", "* :"])
def test_slint_match_element_context_includes_case_header(tmp_path, header):
    base = f"""component Main {{
    match root.choice {{
        {header}
        Text {{
            text: "before";
        }}
    }}
}}
"""
    file = context_file(tmp_path, base, base.replace('"before"', '"after"'), "sample.slint")
    expected = [{"start": 3, "end": 6, "name": "Main.<Text>#1"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


def test_slint_slot_element_context_includes_slot_header(tmp_path):
    base = """component Main {
    content <<
    Text {
        text: "before";
    }
}
"""
    file = context_file(tmp_path, base, base.replace('"before"', '"after"'), "sample.slint")
    expected = [{"start": 2, "end": 5, "name": "Main.<Text>#1"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


def test_slint_global_property_expands_global(tmp_path):
    base = "global Values {\n    property <int> some-value: 1;\n    property <int> other: 2;\n}\n"
    file = context_file(tmp_path, base, base.replace("some-value: 1", "some-value: 3"), "sample.slint")
    expected = [{"start": 1, "end": 4, "name": "Values"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}


@pytest.mark.parametrize("spelling", ["some-value", "some_value"])
def test_slint_lexical_reference_identity_normalizes_separators(spelling):
    source = "component Main { some-value: 1; function run() { debug(root.some_value); } }"
    assert len(references.references(source, "sample.slint", spelling)) == 2


def test_slint_property_alias_definitions_and_inherited_binding_references(tmp_path):
    base = """component Main {
    property label-alias <=> root.label;
    Text {
        text <=> root.label-alias;
    }
}
"""
    symbols = structural.outline_symbols(base, "slint")
    assert list(structural.flatten(symbols)) == ["Main", "Main.label-alias", "Main.<Text>#1"]
    assert [reference.line for reference in references.references(base, "sample.slint", "label-alias")] == [4]
    assert [reference.line for reference in references.references(base, "sample.slint", "text")] == [4]
    file = context_file(
        tmp_path, base, base.replace("text <=> root.label-alias", "text <=> root.other"), "sample.slint"
    )
    expected = [{"start": 3, "end": 5, "name": "Main.<Text>#1"}]
    assert file["symbol_context"]["H0_0"] == {"old": expected, "new": expected}
