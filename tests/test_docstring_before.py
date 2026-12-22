"""Tests for the docstring_before configuration feature."""

import pytest

from maxx.config import ParserConfig
from maxx.objects import Class, Enumeration, Function, Property
from maxx.treesitter import FileParser


class TestDocstringBefore:
    """Test class for docstring_before configuration feature."""

    @pytest.fixture
    def test_file(self, test_files_dir):
        """Path to the test file with comments before definitions."""
        return test_files_dir / "TestDocstringBefore.m"

    def test_properties_docstring_after_default(self, test_file):
        """Test default behavior: comments after properties are used."""
        config = ParserConfig(docstring_before_properties=False)
        class_obj = FileParser(test_file).parse(config=config)

        assert isinstance(class_obj, Class)

        # With default behavior (comment after), comments attach to previous property
        # Comment before Prop1 has no previous property, so Prop1 has no docstring
        prop1 = class_obj.members["Prop1"]
        assert isinstance(prop1, Property)
        # Comment before Prop2 attaches to Prop1 (original behavior)
        assert prop1.docstring is not None
        assert "Another property with docstring before" in prop1.docstring.value

        prop2 = class_obj.members["Prop2"]
        assert isinstance(prop2, Property)
        # No comment after Prop2, so no docstring
        assert prop2.docstring is None

    def test_properties_docstring_before_enabled(self, test_file):
        """Test docstring_before_properties=True: comments before properties are used."""
        config = ParserConfig(docstring_before_properties=True)
        class_obj = FileParser(test_file).parse(config=config)

        assert isinstance(class_obj, Class)

        # With docstring_before enabled, comments before properties should be used
        prop1 = class_obj.members["Prop1"]
        assert isinstance(prop1, Property)
        assert prop1.docstring is not None
        assert "Property with docstring before" in prop1.docstring.value

        prop2 = class_obj.members["Prop2"]
        assert isinstance(prop2, Property)
        assert prop2.docstring is not None
        assert "Another property with docstring before" in prop2.docstring.value

    def test_arguments_docstring_after_default(self, test_file):
        """Test default behavior: comments after arguments are used."""
        config = ParserConfig(docstring_before_arguments=False)
        class_obj = FileParser(test_file).parse(config=config)

        constructor = class_obj.members["TestDocstringBefore"]
        assert isinstance(constructor, Function)

        # With default behavior, comments attach to previous argument
        # Comment before arg1 has no previous argument, so arg1 has no docstring
        arg1 = constructor.arguments["arg1"]
        assert arg1.docstring is not None
        assert "Second argument docstring" in arg1.docstring.value

        # Comment before arg2 attaches to arg1, so arg2 has no docstring
        arg2 = constructor.arguments["arg2"]
        assert arg2.docstring is None

    def test_arguments_docstring_before_enabled(self, test_file):
        """Test docstring_before_arguments=True: comments before arguments are used."""
        config = ParserConfig(docstring_before_arguments=True)
        class_obj = FileParser(test_file).parse(config=config)

        constructor = class_obj.members["TestDocstringBefore"]
        assert isinstance(constructor, Function)

        # With docstring_before enabled, comments before arguments should be used
        arg1 = constructor.arguments["arg1"]
        assert arg1.docstring is not None
        assert "First argument docstring" in arg1.docstring.value

        arg2 = constructor.arguments["arg2"]
        assert arg2.docstring is not None
        assert "Second argument docstring" in arg2.docstring.value

    def test_enumerations_docstring_after_default(self, test_file):
        """Test default behavior: comments after enumerations are used."""
        config = ParserConfig(docstring_before_enumerations=False)
        class_obj = FileParser(test_file).parse(config=config)

        assert isinstance(class_obj, Class)

        # With default behavior (comment after), comments attach to previous enumeration
        # Comment before EnumMember1 has no previous enumeration, so EnumMember1 has no docstring
        enum1 = class_obj.members["EnumMember1"]
        assert isinstance(enum1, Enumeration)
        # Comment before EnumMember2 attaches to EnumMember1 (original behavior)
        assert enum1.docstring is not None
        assert "Second enumeration member docstring" in enum1.docstring.value

        enum2 = class_obj.members["EnumMember2"]
        assert isinstance(enum2, Enumeration)
        # No comment after EnumMember2, so no docstring
        assert enum2.docstring is None

    def test_enumerations_docstring_before_enabled(self, test_file):
        """Test docstring_before_enumerations=True: comments before enumerations are used."""
        config = ParserConfig(docstring_before_enumerations=True)
        class_obj = FileParser(test_file).parse(config=config)

        assert isinstance(class_obj, Class)

        # With docstring_before enabled, comments before enumerations should be used
        enum1 = class_obj.members["EnumMember1"]
        assert isinstance(enum1, Enumeration)
        assert enum1.docstring is not None
        assert "First enumeration member docstring" in enum1.docstring.value

        enum2 = class_obj.members["EnumMember2"]
        assert isinstance(enum2, Enumeration)
        assert enum2.docstring is not None
        assert "Second enumeration member docstring" in enum2.docstring.value

    def test_docstring_before_does_not_leak_and_preserves_multiline(self, tmp_path):
        """Preceding comments must not leak onto undocumented items and must keep all lines."""
        src = tmp_path / "CommentLeakTest.m"
        src.write_text(
            "classdef CommentLeakTest\n"
            "    properties\n"
            "        % Section banner\n"
            "\n"
            "        % Line one of Prop1\n"
            "        % Line two of Prop1\n"
            "        Prop1\n"
            "        Prop2\n"
            "    end\n"
            "    methods\n"
            "        function obj = CommentLeakTest(a, b, opts, extra)\n"
            "            arguments\n"
            "                % Argument banner\n"
            "\n"
            "                % Arg a line 1\n"
            "                % Arg a line 2\n"
            "                a double\n"
            "                b double\n"
            "                % Class-property options doc\n"
            "                opts.?MyOpts\n"
            "                extra.?OtherOpts\n"
            "            end\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        config = ParserConfig(
            docstring_before_properties=True,
            docstring_before_arguments=True,
        )
        cls = FileParser(src).parse(config=config)
        assert isinstance(cls, Class)

        prop1 = cls.members["Prop1"]
        prop2 = cls.members["Prop2"]
        assert isinstance(prop1, Property)
        assert isinstance(prop2, Property)
        assert prop1.docstring is not None
        assert prop1.docstring.value == "Line one of Prop1\nLine two of Prop1"
        assert prop1.docstring.parent is prop1
        assert prop2.docstring is None

        ctor = cls.members["CommentLeakTest"]
        assert isinstance(ctor, Function)
        arg_a = ctor.arguments["a"]
        arg_b = ctor.arguments["b"]
        assert arg_a.docstring is not None
        assert arg_a.docstring.value == "Arg a line 1\nArg a line 2"
        assert arg_a.docstring.parent is arg_a
        assert arg_b.docstring is None

        arg_opts = ctor.arguments["opts"]
        arg_extra = ctor.arguments["extra"]
        assert arg_opts.docstring is not None
        assert arg_opts.docstring.value == "Class-property options doc"
        assert arg_opts.docstring.parent is arg_opts
        assert arg_extra.docstring is None

    def test_docstring_after_preserves_multiline(self, tmp_path):
        """Multi-line comments after a property or argument keep all consecutive lines."""
        src = tmp_path / "MultilineAfterTest.m"
        src.write_text(
            "classdef MultilineAfterTest\n"
            "    properties\n"
            "        Prop1 % Prop line 1\n"
            "        % Prop line 2\n"
            "        Prop2 %#ok<INUSD>\n"
            "        Prop3 % Trailing prop doc\n"
            "    end\n"
            "    methods\n"
            "        function obj = MultilineAfterTest(a, b, c)\n"
            "            arguments\n"
            "                a double % Arg line 1\n"
            "                % Arg line 2\n"
            "                b double %#ok<INUSD>\n"
            "                c double % Trailing arg doc\n"
            "            end\n"
            "        end\n"
            "    end\n"
            "end\n",
            encoding="utf-8",
        )

        cls = FileParser(src).parse(config=ParserConfig())
        assert isinstance(cls, Class)

        prop1 = cls.members["Prop1"]
        prop2 = cls.members["Prop2"]
        prop3 = cls.members["Prop3"]
        assert isinstance(prop1, Property)
        assert isinstance(prop2, Property)
        assert isinstance(prop3, Property)
        assert prop1.docstring is not None
        assert prop1.docstring.value == "Prop line 1\nProp line 2"
        assert prop1.docstring.parent is prop1
        assert prop2.docstring is None
        assert prop3.docstring is not None
        assert prop3.docstring.value == "Trailing prop doc"
        assert prop3.docstring.parent is prop3

        ctor = cls.members["MultilineAfterTest"]
        assert isinstance(ctor, Function)
        arg_a = ctor.arguments["a"]
        arg_b = ctor.arguments["b"]
        arg_c = ctor.arguments["c"]
        assert arg_a.docstring is not None
        assert arg_a.docstring.value == "Arg line 1\nArg line 2"
        assert arg_a.docstring.parent is arg_a
        assert arg_b.docstring is None
        assert arg_c.docstring is not None
        assert arg_c.docstring.value == "Trailing arg doc"
        assert arg_c.docstring.parent is arg_c
