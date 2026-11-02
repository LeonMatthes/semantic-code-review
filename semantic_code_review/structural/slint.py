from __future__ import annotations

from tree_sitter import Language, Node

_DEFINITIONS = {
    "component_definition": "component",
    "global_definition": "global",
    "interface_definition": "interface",
    "struct_definition": "struct",
    "enum_definition": "enum",
    "function_definition": "function",
    "function_declaration": "function",
    "property": "property",
    "binding_alias": "property",
    "callback": "callback",
    "callback_alias": "callback",
    "callback_event": "handler",
    "changed_event": "handler",
}

TAGS = (
    "\n".join(
        f"({node_type} {'property' if node_type == 'changed_event' else 'name'}: (_) @name) @definition.{kind}"
        for node_type, kind in _DEFINITIONS.items()
    )
    + """
(component type: (_) @name) @definition.element
(expression (simple_identifier) @reference.name)
(function_call name: (simple_identifier) @reference.call)
(binding_alias name: (simple_identifier) @reference.property)
(property_assignment property: (simple_identifier) @reference.property)
(callback_event name: (simple_identifier) @reference.callback)
(changed_event property: (simple_identifier) @reference.property)
(import_type import_name: (user_type_identifier) @reference.type)
(export_type local_name: (_) @reference.type)
(component type: (_) @reference.type)
(component_modifier base_type: (_) @reference.type)
(component_definition base_type: (_) @reference.type)
(implement_statement interface: (_) @reference.type)
(implement_statement target: (_) @reference.name)
(type (user_type_identifier) @reference.type)
"""
)


def support() -> tuple[Language, str]:
    import tree_sitter_slint

    return Language(tree_sitter_slint.language()), TAGS


def signature(node: Node, source: bytes) -> str | None:
    action = node.child_by_field_name("action")
    end = action.start_byte if action is not None else node.end_byte
    for child in node.named_children:
        if child.type in ("block", "global_block", "interface_block", "struct_block", "enum_block", "imperative_block"):
            end = child.start_byte
            break
    if node.type == "property":
        name = node.child_by_field_name("name")
        if name is not None:
            end = name.end_byte
    text = source[node.start_byte : end].decode("utf-8", "replace").rstrip().removesuffix(";").rstrip()
    return " ".join(text.split()) or None


def definition_name(node: Node, name: str, source: bytes) -> str:
    if node.type == "component":
        identifier = node.child_by_field_name("id")
        return source[identifier.start_byte : identifier.end_byte].decode() if identifier is not None else f"<{name}>"
    if node.type == "callback_event":
        return f"{name} =>"
    if node.type == "changed_event":
        return f"changed {name} =>"
    return name


def context_nodes(node: Node) -> list[Node]:
    nodes = []
    parent = node.parent
    while parent is not None and parent.type in (
        "exported_definition",
        "rust_attr",
        "if_statement",
        "for_loop",
        "match_case",
        "wildcard_match_case",
        "slot_assignment",
    ):
        nodes.append(parent)
        parent = parent.parent
    return nodes


def is_property_alias(node: Node) -> bool:
    return node.type == "binding_alias" and any(child.type == "property" for child in node.children)
