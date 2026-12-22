"""Tree-sitter queries to extract information from MATLAB files."""

from __future__ import annotations

import textwrap
import warnings
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Any

import charset_normalizer
import tree_sitter_matlab as tsmatlab
from loguru import logger
from tree_sitter import Language, Node, Parser, Query, QueryCursor, Tree, TreeCursor

from maxx.config import ParserConfig
from maxx.enums import AccessKind, ArgumentKind
from maxx.expressions import Expr
from maxx.objects import (
    Argument,
    Arguments,
    Class,
    Docstring,
    Enumeration,
    Function,
    Property,
    Script,
)

if TYPE_CHECKING:
    from maxx.collection import PathsCollection


__all__ = ["FileParser"]


with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    LANGUAGE = Language(tsmatlab.language())
PARSER = Parser(LANGUAGE)

FILE_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(source_file .
    (comment)* @header .
    [
        (function_definition) @function
        (class_definition) @type
    ]?
)
""",
    )
)


FUNCTION_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(function_definition .
    ("function")
    (function_output .
        [
            (identifier) @output
            (multioutput_variable .
                [
                    (identifier) @output
                    _
                ]*
            )
        ]
    )?
    [
        ("set.") @setter
        ("get.") @getter
    ]?
    (identifier) @name
    (function_arguments .
        [
            (identifier) @input
            _
        ]*
    )?
    (comment)* @docstring
    (arguments_statement)* @arguments
)""",
    )
)


ARGUMENTS_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(arguments_statement .
    ("arguments")
    (attributes
        (identifier) @attributes
    )?
    (comment)?
    ("\\n")?
    [
        (property) @arguments_items
        (class_property) @arguments_items
        (comment) @arguments_items
        ("\\n")
        (";")
    ]+
)""",
    )
)


PROPERTY_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(property .
    [
        (identifier) @name
        (property_name
            (identifier) @options .
            (".") .
            (identifier) @name
        )
    ]
    (dimensions
        [
            (number) @dimensions
            (spread_operator) @dimensions
            _
        ]*
    )?
    [
        (identifier)
        (property_name)
    ]? @type
    (validation_functions)? @validators
    (default_value
        ("=")
        _+ @default
    )?
)""",
    )
)


ATTRIBUTE_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(attribute
    (identifier) @name
    (
        ("=")
        _+ @value
    )?
)""",
    )
)


CLASS_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
("classdef" .
    (attributes
        (attribute) @attributes
    )?
    (identifier) @name
    (superclasses
        (property_name) @bases
    )? .
    (comment)* @docstring
    ("\\n")?
    [
        (comment)
        (methods) @methods
        (properties) @properties
        (enumeration) @enumeration
        ("\\n")
    ]*
)""",
    )
)


METHODS_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
(methods .
    [
        (comment)
        ("\\n")
    ]* .
    (attributes
        (attribute) @attributes
    )? .
    (comment)* .
    (
        ("\\n")* .
        (comment)* .
        [
            (function_definition) @methods
            ("\\n")
            (";")
        ]*
    )*
)""",
    )
)

PROPERTIES_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
("properties" .
    (comment)* .
    (attributes
        (attribute) @attributes
    )? .
    (comment)* .
    (
        ("\\n")* .
        [
            (property) @properties_items
            (comment) @properties_items
            ("\\n")
            (";")
        ]*
    )*
)""",
    )
)

ENUMERATIONS_QUERY = QueryCursor(
    Query(
        LANGUAGE,
        """
("enumeration" .
    ("\\n")* .
    [
        (enum
            (identifier) @content
            (
                ("(")
                (_)+ @content
                (")")
            )?
        )
        (comment) @content
        ("\\n")
        (";")
    ]*
)""",
    )
)


def _strtobool(value: str) -> bool:
    """
    Convert a string representation of truth to boolean.

    Args:
        value: The string to convert. Expected values are "true", "1" for True, and any other value for False.

    Returns:
        True if the input string is "true" or "1" (case insensitive), otherwise False.
    """
    if value.lower() in ["true", "1"]:
        return True
    else:
        return False


def _dedent(lines: list[str]) -> list[str]:
    """
    Remove the common leading whitespace from each line in the given list of lines.

    Args:
        lines: A list of strings where each string represents a line of text.

    Returns:
        A list of strings with the common leading whitespace removed from each line.
    """
    text = "\n".join(lines)
    dedented_text = textwrap.dedent(text)
    return dedented_text.split("\n")


def _sort_nodes(nodes: list[Node]) -> list[Node]:
    """
    Sort a list of nodes based on their start point.

    Args:
        nodes: A list of Node objects to be sorted.

    Returns:
        A new list of Node objects sorted by their start point.
    """
    return sorted(nodes, key=lambda node: node.start_point)


def _append_member_comment(
    pending_comments: list[Node], comment_node: Node, *, docstring_before: bool
) -> None:
    """Accumulate consecutive member comment nodes, resetting across blank lines in before-mode."""
    if (
        docstring_before
        and pending_comments
        and comment_node.start_point.row > pending_comments[-1].end_point.row + 1
    ):
        pending_comments.clear()
    pending_comments.append(comment_node)


class _TextNode:
    """A minimal node-like wrapper to build an ``Expr`` from raw text."""

    __slots__ = ("text",)

    def __init__(self, text: bytes) -> None:
        self.text = text


class FileParser(object):
    """
    A class to parse MATLAB files using Tree-sitter.

    Attributes:
        filepath (Path): The path to the MATLAB file.
        encoding (str): The encoding of the file content.
        content: Returns the decoded content of the file.

    Methods:
        parse(**kwargs) -> Object: Parses the MATLAB file and returns a Object.
    """

    def __init__(self, filepath: Path, paths_collection: "PathsCollection | None" = None) -> None:
        """
        Initialize the object with the given file path.

        Args:
            filepath (Path): The path to the file to be processed.
        """
        self.filepath: Path = filepath
        self.paths_collection: PathsCollection | None = paths_collection
        result = charset_normalizer.from_path(filepath).best()
        self.encoding: str = result.encoding if result else "utf-8"
        with open(filepath, "rb") as f:
            self._content: bytes = f.read()
        self._node: Node | None = None
        logger.debug(f"Initialized FileParser for {filepath}")

    @property
    def content(self):
        """
        Property that decodes and returns the content using the specified encoding.

        Returns:
            str: The decoded content.
        """
        return self._content.decode(self.encoding, errors="replace")

    def parse(self, config: ParserConfig | None = None, **kwargs: Any) -> Function | Class | Script:
        """
        Parse the content of the file and return a Object.

        This method uses a tree-sitter parser to parse the content of the file
        and extract relevant information to create a Object. It handles
        different types of Matlab constructs such as functions and classes.

        Args:
            config: Configuration object controlling parser behavior. If None,
                default configuration is used.
            **kwargs: Additional keyword arguments to pass to the parsing methods.

        Returns:
            Object: An instance of Object representing the parsed content.

        Raises:
            ValueError: If the file could not be parsed.
        """
        try:
            tree: Tree = PARSER.parse(self._content)
            cursor: TreeCursor = tree.walk()
            node: Node | None = cursor.node

            if node is None:
                logger.error(f"Tree-sitter failed to parse file: {self.filepath}")
                raise ValueError(f"The file {self.filepath} could not be parsed.")
            captures = FILE_QUERY.captures(node)

            if config is None:
                config = ParserConfig()

            if TYPE_CHECKING:
                object: Function | Class | Script | None = None
            if "function" in captures:
                logger.debug(f"Parsing function in file: {self.filepath}")
                object = self._parse_function(captures["function"][0], config, **kwargs)
            elif "type" in captures:
                logger.debug(f"Parsing class in file: {self.filepath}")
                object = self._parse_class(captures["type"][0], config, **kwargs)
            else:
                logger.debug(f"Parsing script in file: {self.filepath}")
                object = Script(self.filepath.stem, filepath=self.filepath, node=node, **kwargs)

            if not object.docstring:
                object.docstring = self._comment_docstring(
                    captures.get("header", None), parent=object
                )

            logger.info(f"Parsed object type: {type(object).__name__} for file: {self.filepath}")
            return object

        except Exception as ex:
            logger.error(f"Exception while parsing {self.filepath}: {ex}")
            syntax_error = SyntaxError("Error parsing Matlab file")
            syntax_error.filename = str(self.filepath)
            if self._node is not None:
                if self._node.text is not None:
                    indentation: str = " " * self._node.start_point.column
                    syntax_error.text = indentation + self._node.text.decode(
                        self.encoding, errors="replace"
                    )
                syntax_error.lineno = self._node.start_point.row + 1
                syntax_error.offset = self._node.start_point.column + 1
                syntax_error.end_lineno = self._node.end_point.row + 1
                syntax_error.end_offset = self._node.end_point.column + 1
            raise syntax_error from ex

    def _parse_class(self, node: Node, config: ParserConfig, **kwargs: Any) -> Class:
        """
        Parse a class node and return a Class or Class object.

        This method processes a class node captured by the CLASS_QUERY and extracts
        its bases, docstring, attributes, properties, and methods. It constructs
        and returns a Class or Class object based on the parsed information.

        Args:
            node (Node): The class node to parse.
            config: Configuration object controlling parser behavior.
            **kwargs: Additional keyword arguments to pass to the Class or Class object.

        Returns:
            Class: The parsed Class or Class object.
        """
        self._node = node
        saved_kwargs = {key: value for key, value in kwargs.items()}
        captures = CLASS_QUERY.captures(node)

        bases = self._decode_from_capture(captures, "bases")
        docstring = self._comment_docstring(captures.get("docstring", None))

        attribute_pairs = [self._parse_attribute(node) for node in captures.get("attributes", [])]
        for key, value in attribute_pairs:
            if key in ["Sealed", "Abstract", "Hidden"]:
                kwargs[key] = value

        class_name = self.filepath.stem
        object = Class(
            class_name,
            lineno=node.range.start_point.row + 1,
            endlineno=node.range.end_point.row + 1,
            node=node,
            bases=bases,
            docstring=docstring,
            filepath=self.filepath,
            **kwargs,
        )

        def add_enum(identifier, after_comments, value_nodes):
            docstring = (
                self._comment_docstring(after_comments, parent=object) if after_comments else None
            )
            value = Expr(value_nodes, self.encoding) if value_nodes else None
            enumeration = Enumeration(identifier, docstring=docstring, parent=object, value=value)
            object.members[enumeration.name] = enumeration

        for enumeration_captures in [
            ENUMERATIONS_QUERY.captures(n) for n in _sort_nodes(captures.get("enumeration", []))
        ]:
            identifier: str = ""
            value_nodes: list[Node] = []
            after_comments: list[Node] = []
            before_comments: list[Node] = []

            for n in _sort_nodes(enumeration_captures["content"]):
                match n.type:
                    case "identifier":
                        if identifier:
                            if config.docstring_before_enumerations:
                                add_enum(identifier, before_comments, value_nodes)
                            else:
                                add_enum(identifier, after_comments, value_nodes)
                        identifier: str = self._decode(n)
                        before_comments = [n for n in after_comments]
                        after_comments = []
                        value_nodes = []
                    case "comment":
                        after_comments.append(n)
                    case _:
                        value_nodes.append(n)
            else:
                if identifier:
                    if config.docstring_before_enumerations:
                        add_enum(identifier, before_comments, value_nodes)
                    else:
                        add_enum(identifier, after_comments, value_nodes)

        for property_captures in [
            PROPERTIES_QUERY.captures(n) for n in _sort_nodes(captures.get("properties", []))
        ]:
            property_kwargs = {key: value for key, value in saved_kwargs.items()}
            attribute_pairs = [
                self._parse_attribute(n) for n in property_captures.get("attributes", [])
            ]
            for key, value in attribute_pairs:
                if key in [
                    "AbortSet",
                    "Abstract",
                    "Constant",
                    "Dependant",
                    "GetObservable",
                    "Hidden",
                    "NonCopyable",
                    "SetObservable",
                    "Transient",
                    "WeakHandle",
                ]:
                    property_kwargs[key] = value
                elif key in ["Access", "GetAccess", "SetAccess"]:
                    if value in ["public", "protected", "private", "immutable"]:
                        property_kwargs[key] = AccessKind(value)
                    else:
                        property_kwargs[key] = AccessKind.private

            prop = None
            pending_comments: list[Node] = []
            properties_items = _sort_nodes(property_captures.get("properties_items", []))
            for properties_node in properties_items:
                if properties_node.type == "comment":
                    _append_member_comment(
                        pending_comments,
                        properties_node,
                        docstring_before=config.docstring_before_properties,
                    )
                    continue

                if not config.docstring_before_properties and prop is not None and pending_comments:
                    self._attach_member_comments(prop, pending_comments)
                    pending_comments = []

                prop_before_doc = (
                    self._comment_docstring(pending_comments)
                    if config.docstring_before_properties and pending_comments
                    else None
                )
                pending_comments = []

                prop_captures = PROPERTY_QUERY.captures(properties_node)

                prop = Property(
                    self._first_from_capture(prop_captures, "name"),
                    dimensions=self._decode_from_capture(prop_captures, "dimensions")
                    if "dimensions" in prop_captures
                    else None,
                    type=Expr(prop_captures["type"], self.encoding)
                    if "type" in prop_captures
                    else None,
                    validators=Expr(prop_captures["validators"], self.encoding)
                    if "validators" in prop_captures
                    else None,
                    default=Expr(prop_captures["default"], self.encoding)
                    if "default" in prop_captures
                    else None,
                    docstring=prop_before_doc,
                    parent=object,
                    node=properties_node,
                    **property_kwargs,
                )
                object.members[prop.name] = prop

            if not config.docstring_before_properties and prop is not None and pending_comments:
                self._attach_member_comments(prop, pending_comments)

        for method_captures in [
            METHODS_QUERY.captures(n) for n in _sort_nodes(captures.get("methods", []))
        ]:
            method_kwargs = {key: value for key, value in saved_kwargs.items()}
            attribute_pairs = [
                self._parse_attribute(n) for n in method_captures.get("attributes", [])
            ]
            for key, value in attribute_pairs:
                if key in [
                    "Abstract",
                    "Hidden",
                    "Sealed",
                    "Static",
                ]:
                    method_kwargs[key] = value
                elif key == "Access":
                    if value in ["public", "protected", "private", "immutable"]:
                        method_kwargs[key] = AccessKind(value)
                    else:
                        method_kwargs[key] = AccessKind.private
            for method_node in method_captures.get("methods", []):
                method = self._parse_function(
                    method_node, config, method=True, parent=object, **method_kwargs
                )
                if method.name != self.filepath.stem and not method.Static and method.arguments:
                    # Remove self from first method capture_argument
                    method.arguments._args = method.arguments._args[1:]
                if method.is_getter and method.name in object.members:
                    prop = object.members[method.name]
                    if isinstance(prop, Property):
                        prop.getter = method
                    else:
                        # This can be either an error or that it is a getter in an inherited class
                        pass
                elif method.is_setter and method.name in object.members:
                    prop = object.members[method.name]
                    if isinstance(prop, Property):
                        prop.setter = method
                    else:
                        # This can be either an error or that it is a setter in an inherited class
                        pass
                else:
                    object.members[method.name] = method

        return object

    def _parse_attribute(self, node: Node) -> tuple[str, Any]:
        """
        Parse an attribute from a given node.

        Args:
            node (Node): The node to parse the attribute from.

        Returns:
            tuple[str, Any]: A tuple containing the attribute key and its value.
                             The value is `True` if no value is specified,
                             otherwise it is the parsed value which can be a boolean or a string.
        """
        self._node = node
        captures = ATTRIBUTE_QUERY.captures(node)

        key = self._first_from_capture(captures, "name")
        if TYPE_CHECKING:
            value: bool | str = ""
        if "value" not in captures:
            value = True
        elif captures["value"][0].type == "boolean":
            value = _strtobool(self._first_from_capture(captures, "value"))
        else:
            value = self._first_from_capture(captures, "value")

        return (key, value)

    def _parse_function(
        self, node: Node, config: ParserConfig, method: bool = False, **kwargs: Any
    ) -> Function:
        """
        Parse a function node and return a Function object.

        Args:
            node (Node): The node representing the function in the syntax tree.
            config: Configuration object controlling parser behavior.
            method (bool, optional): Whether the function is a method. Defaults to False.
            **kwargs: Additional keyword arguments to pass to the Function object.

        Returns:
            Function: The parsed function object.

        Raises:
            KeyError: If required captures are missing from the node.

        """
        self._node = node
        captures: dict = FUNCTION_QUERY.matches(node)[0][1]

        input_names = self._decode_from_capture(captures, "input")
        arguments: dict = (
            OrderedDict(
                (name, Argument(name, kind=ArgumentKind.positional_only)) for name in input_names
            )
            if input_names
            else {}
        )
        output_names = self._decode_from_capture(captures, "output")
        returns: dict = (
            OrderedDict(
                (name, Argument(name, kind=ArgumentKind.positional_only)) for name in output_names
            )
            if output_names
            else {}
        )
        if method:
            function_name = self._first_from_capture(captures, "name")
        else:
            function_name = self.filepath.stem

        object: Function = Function(
            function_name,
            lineno=node.range.start_point.row + 1,
            endlineno=node.range.end_point.row + 1,
            filepath=self.filepath,
            docstring=self._comment_docstring(captures.get("docstring", None)),
            getter="getter" in captures,
            setter="setter" in captures,
            node=node,
            **kwargs,
        )

        captures_arguments = [
            ARGUMENTS_QUERY.captures(node) for node in captures.get("arguments", [])
        ]
        for capture_arguments in captures_arguments:
            attributes = self._decode_from_capture(capture_arguments, "attributes")
            is_input = attributes is None or "Input" in attributes or "Output" not in attributes

            arguments_items = _sort_nodes(capture_arguments.get("arguments_items", []))
            if not arguments_items:
                continue

            argument: Argument | None = None
            pending_comments: list[Node] = []
            for arglist_node in arguments_items:
                if arglist_node.type == "comment":
                    _append_member_comment(
                        pending_comments,
                        arglist_node,
                        docstring_before=config.docstring_before_arguments,
                    )
                    continue

                if (
                    not config.docstring_before_arguments
                    and argument is not None
                    and pending_comments
                ):
                    self._attach_member_comments(argument, pending_comments)
                    pending_comments = []

                before_comments = pending_comments if config.docstring_before_arguments else []
                pending_comments = []

                # Name-value arguments from class properties: `opts.?Class.path`
                # The class path is stored as a single-element Expr so that
                # `str()` yields the dotted path while consumers can still
                # cross-reference the class.
                if arglist_node.type == "class_property":
                    opts_name, _, class_path = self._decode(arglist_node).partition(".?")
                    class_path = class_path.strip().rstrip(";").strip()
                    if not class_path:
                        continue
                    arguments.pop(opts_name, None)
                    argument = arguments[opts_name] = Argument(
                        opts_name, kind=ArgumentKind.keyword_only, node=arglist_node
                    )
                    argument.type = Expr(
                        [_TextNode(class_path.encode(self.encoding))],  # ty: ignore[invalid-argument-type]
                        self.encoding,
                    )
                    if before_comments:
                        self._attach_member_comments(argument, before_comments)
                    continue

                capture_argument = PROPERTY_QUERY.captures(arglist_node)
                arg_name = self._first_from_capture(capture_argument, "name")

                if "options" in capture_argument:
                    options_name = self._first_from_capture(capture_argument, "options")
                    arguments.pop(options_name, None)
                    argument = arguments[arg_name] = Argument(
                        arg_name, kind=ArgumentKind.keyword_only, node=arglist_node
                    )
                else:
                    if is_input:
                        argument = arguments.get(arg_name, Argument(arg_name))
                    else:
                        argument = returns.get(arg_name, Argument(arg_name))

                    if "default" in capture_argument:
                        argument.kind = ArgumentKind.optional
                    else:
                        argument.kind = ArgumentKind.positional_only

                # Attach pending docstring if in before mode
                if before_comments:
                    self._attach_member_comments(argument, before_comments)

                if "dimensions" in capture_argument:
                    argument.dimensions = self._decode_from_capture(capture_argument, "dimensions")

                if "type" in capture_argument:
                    argument.type = Expr(capture_argument["type"], self.encoding)

                if "validators" in capture_argument:
                    argument.validators = Expr(capture_argument["validators"], self.encoding)

                if "default" in capture_argument:
                    argument.default = Expr(capture_argument["default"], self.encoding)

            if not config.docstring_before_arguments and argument is not None and pending_comments:
                self._attach_member_comments(argument, pending_comments)

        object.arguments = Arguments(*list(arguments.values()))
        if returns:
            object.returns = Arguments(*list(returns.values()))
        return object

    def _decode(self, node: Node) -> str:
        """
        Decode the text of a given node using the specified encoding.

        Args:
            node: The node whose text needs to be decoded.

        Returns:
            The decoded text of the node. If the node or its text is None, returns an empty string.
        """
        self._node = node
        return (
            node.text.decode(self.encoding, errors="replace")
            if node is not None and node.text is not None
            else ""
        )

    def _decode_from_capture(self, capture: dict[str, list[Node]], key: str) -> list[str]:
        """
        Decode elements from a capture dictionary based on a specified key.

        Args:
            capture: A dictionary where the keys are strings and the values are lists of Node objects.
            key: The key to look for in the capture dictionary.

        Returns:
            A list of decoded strings corresponding to the elements associated with the specified key in the capture dictionary.
        """
        if key not in capture:
            return []
        else:
            return [self._decode(element) for element in capture[key]]

    def _first_from_capture(self, capture: dict[str, list[Node]], key: str) -> str:
        """
        Retrieve the first decoded string from a capture dictionary for a given key.

        Args:
            capture: A dictionary where the key is a string and the value is a list of Node objects.
            key: The key to look up in the capture dictionary.

        Returns:
            The first decoded string if available, otherwise an empty string.
        """
        decoded = self._decode_from_capture(capture, key)
        if decoded:
            return decoded[0]
        else:
            return ""

    def _attach_member_comments(self, target: Property | Argument, comments: list[Node]) -> None:
        """Attach accumulated comment nodes as a docstring on a property or argument."""
        doc = self._comment_docstring(comments, parent=target)
        if doc is not None:
            target.docstring = doc

    def _comment_docstring(
        self, nodes: list[Node] | Node | None, parent: Any = None
    ) -> Docstring | None:
        """
        Extract and process a docstring from given nodes.

        This method processes nodes to extract a docstring, handling different
        comment styles and blocks. It supports both single-line and multi-line
        comments, as well as special comment blocks delimited by `%{` and `%}`.

        Args:
            nodes (list[Node] | Node | None): The nodes from which to extract the docstring.

        Returns:
            Docstring | None: The extracted and processed docstring, or None if no docstring is found.

        Raises:
            LookupError: If a line does not start with a comment character.
        """
        if nodes is None:
            return None
        elif isinstance(nodes, list):
            nodes = _sort_nodes(nodes)
            # Ensure that if there is a gap between subsequent comment nodes, only the first block is considered
            if gaps := (
                end.start_point.row - start.end_point.row
                for (start, end) in zip(nodes[:-1], nodes[1:])
            ):
                first_gap_index = next((i for i, gap in enumerate(gaps) if gap > 1), None)
                nodes = nodes[: first_gap_index + 1] if first_gap_index is not None else nodes

            lineno = nodes[0].range.start_point.row + 1
            endlineno = nodes[-1].range.end_point.row + 1
            lines = iter(
                [
                    line
                    for lines in [self._decode(node).splitlines() for node in nodes]
                    for line in lines
                ]
            )
        elif isinstance(nodes, Node):
            lineno = nodes.range.start_point.row + 1
            endlineno = nodes.range.end_point.row + 1
            lines = iter(self._decode(nodes).splitlines())

        docstring: list[str] = []
        uncommented: list[str] = []

        while True:
            try:
                line = next(lines).lstrip()
            except StopIteration:
                break

            # Exclude all pragma's (e.g. `%#codegen`, `%#ok<MSG-ID>`)
            if line.startswith("%#"):
                continue

            if "--8<--" in line:
                continue

            if line[:2] == "%{" or line[:2] == "%%":
                if uncommented:
                    docstring += _dedent(uncommented)
                    uncommented = []
                if line[:2] == "%%":
                    docstring.append(line[2:].lstrip())
                    continue

                comment_block = []
                line = line[2:]
                while "%}" not in line:
                    comment_block.append(line)
                    try:
                        line = next(lines)
                    except StopIteration:
                        break
                else:
                    last_line = line[: line.index("%}")]
                    if last_line:
                        comment_block.append(last_line)
                docstring.append(comment_block[0])
                docstring += _dedent(comment_block[1:])

            elif line[0] == "%":
                uncommented.append(line[1:])
            else:
                raise LookupError

        if uncommented:
            docstring += _dedent(uncommented)

        if not docstring:
            return None

        return Docstring(
            "\n".join(docstring),
            lineno=lineno,
            endlineno=endlineno,
            parent=parent,
        )
