"""Functions and classes for collecting MATLAB objects from paths."""

from __future__ import annotations

from collections import defaultdict, deque
from pathlib import Path
from typing import Any, ItemsView, KeysView, Sequence, TypeVar, ValuesView, cast

from griffe._internal.models import Object as GriffeObject
from loguru import logger

from maxx.config import ParserConfig
from maxx.mixins import PathMixin
from maxx.objects import (
    Alias,
    Class,
    ClassFolder,
    Docstring,
    Folder,
    Function,
    Namespace,
    Object,
)
from maxx.treesitter import FileParser

MFILE_SUFFIX = ".m"
MLX_SUFFIX = ".mlx"
CLASSFOLDER_PREFIX = "@"
NAMESPACE_PREFIX = "+"
FOLDER_PREFIXES = (CLASSFOLDER_PREFIX, NAMESPACE_PREFIX)
PRIVATE_FOLDER = "private"
CONTENTS_FILE = "Contents.m"


PathType = TypeVar("PathType", bound=Object)

__all__ = ["LinesCollection", "PathsCollection"]


class _PathGlobber:
    """
    A class to recursively glob paths as MATLAB would do it.
    """

    def __init__(self, path: Path, recursive: bool = False, parse_live_scripts: bool = False):
        self._idx = 0
        self._paths: list[Path] = []
        self._parse_live_scripts = parse_live_scripts
        self._glob(path, recursive)

    def _glob(self, path: Path, recursive: bool = False):
        for member in path.iterdir():
            if (
                member.is_dir()
                and recursive
                and member.name[0] not in FOLDER_PREFIXES
                and member.stem != PRIVATE_FOLDER
            ):
                # Check if this directory contains any .m files in subdirectories
                has_mfiles = any(
                    subfile.suffix == MFILE_SUFFIX
                    for subfile in member.rglob("*")
                    if subfile.is_file()
                )
                if has_mfiles:
                    self._paths.append(member)
                self._glob(member, recursive=True)
            elif member.is_dir() and member.stem[0] in FOLDER_PREFIXES:
                self._paths.append(member)
                self._glob(member)
            elif (
                member.is_file() and member.suffix == MFILE_SUFFIX and member.name != CONTENTS_FILE
            ):
                self._paths.append(member)
            elif member.is_file() and member.suffix == MLX_SUFFIX and self._parse_live_scripts:
                self._paths.append(member)

    def max_stem_length(self) -> int:
        return max(len(path.stem) for path in self._paths)

    def __len__(self):
        return len(self._paths)

    def __iter__(self):
        return self

    def __next__(self):
        try:
            item = self._paths[self._idx]
        except IndexError as err:
            raise StopIteration from err
        self._idx += 1
        return item


class _PathResolver:
    """
    A class to lazily collect and object MATLAB objects from a given path.

    Methods:
        is_class_folder: Checks if the path is a class folder.
        is_namespace: Checks if the path is a namespace.
        is_in_namespace: Checks if the path is within a namespace.
        name: Returns the name of the MATLAB object, including namespace if applicable.
        object: Collects and returns the MATLAB object object..
    """

    def __init__(self, path: Path, paths_collection: "PathsCollection"):
        if not path.exists():
            logger.error(f"Path does not exist: {path}")
            raise FileNotFoundError(f"Path does not exist: {path}")
        self._path: Path = path
        self._object: Object | None = None
        self._paths_collection: "PathsCollection" = paths_collection

    @property
    def is_folder(self) -> bool:
        return (
            self._path.is_dir()
            and bool(self._path.name)
            and self._path.name[0] not in FOLDER_PREFIXES
        )

    @property
    def is_class_folder(self) -> bool:
        return (
            self._path.is_dir()
            and bool(self._path.name)
            and self._path.name[0] == CLASSFOLDER_PREFIX
        )

    @property
    def is_namespace(self) -> bool:
        return (
            self._path.is_dir() and bool(self._path.name) and self._path.name[0] == NAMESPACE_PREFIX
        )

    @property
    def is_in_namespace(self) -> bool:
        return (
            self._path.is_dir()
            and bool(self._path.parent.name)
            and self._path.parent.name[0] == NAMESPACE_PREFIX
        )

    @property
    def name(self):
        if self.is_in_namespace:
            parts = list(self._path.parts)
            item = len(parts) - 2
            nameparts = []
            while item >= 0:
                if parts[item][0] != NAMESPACE_PREFIX:
                    break
                nameparts.append(parts[item][1:])
                item -= 1
            nameparts.reverse()
            namespace = ".".join(nameparts) + "."
        else:
            namespace = ""

        if self.is_class_folder or self.is_namespace:
            name = namespace + self._path.name[1:]
        else:
            name = namespace + self._path.stem

        if self.is_namespace:
            return NAMESPACE_PREFIX + name
        else:
            return name

    def __call__(self) -> Object | None:
        if not self._path.exists():
            logger.error(f"Path does not exist when resolving: {self._path}")
            raise FileNotFoundError(f"Path does not exist: {self._path}")

        if self._object is None:
            if self.is_class_folder:
                self._object = self._collect_classfolder(self._path)
            elif self.is_namespace:
                self._object = self._collect_namespace(self._path)
            elif self.is_folder:
                self._object = self._collect_folder(self._path)
            else:
                self._object = self._collect_path(self._path)
        if self._object is not None and self.is_in_namespace:
            parent = self._paths_collection._objects[self._path.parent]
            if isinstance(parent, Namespace):
                self._object.parent = parent
            else:
                ValueError("Parent must be a namespace")
        return self._object

    def _collect_path(self, path: Path, **kwargs: Any) -> Object:
        if path.suffix == MLX_SUFFIX:
            from maxx.livescript import LiveScriptParser

            parser = LiveScriptParser(path, paths_collection=self._paths_collection)
            return parser.parse()
        file = FileParser(path, paths_collection=self._paths_collection)
        object = file.parse(
            config=self._paths_collection._parser_config,
            paths_collection=self._paths_collection,
            **kwargs,
        )
        self._paths_collection.lines_collection[path] = file.content.split("\n")
        return object

    def _collect_directory(self, path: Path, object: PathType, set_parent: bool = False) -> None:
        for item in path.iterdir():
            if item.is_file() and item.suffix == MFILE_SUFFIX:
                if item.name == CONTENTS_FILE:
                    contentsfile = self._collect_path(item)
                    object.docstring = contentsfile.docstring
                else:
                    if item not in self._paths_collection._objects:
                        logger.warning(f"Path not found in collection (file): {item}")
                        raise KeyError(f"Path not found in collection: {item}")
                    subobject = self._paths_collection._objects[item].target
                    if subobject is not None:
                        object.members[subobject.name] = subobject
                        if set_parent:
                            subobject.parent = object
            elif item.is_dir() and item.name[0] in FOLDER_PREFIXES:
                if item not in self._paths_collection._objects:
                    logger.warning(f"Path not found in collection (dir): {item}")
                    raise KeyError(f"Path not found in collection: {item}")
                subobject = self._paths_collection._objects[item].target
                if subobject is not None:
                    object.members[subobject.name] = subobject
                    if set_parent:
                        subobject.parent = object
                        if isinstance(subobject, ClassFolder) and subobject.classfile:
                            subobject.classfile.parent = object
            elif item.is_dir() and object.is_folder:
                if item not in self._paths_collection._objects:
                    continue
                subobject = self._paths_collection._objects[item].target
                if subobject is not None:
                    object.members[subobject.name] = subobject
                    subobject.parent = object
        if object.docstring is None:
            object.docstring = self._collect_readme_md(path, object)

    def _collect_classfolder(self, path: Path) -> ClassFolder | None:
        object = ClassFolder(path.stem[1:], filepath=path, paths_collection=self._paths_collection)
        self._collect_directory(path, object, set_parent=True)
        classname = path.stem[1:]
        classfile = object.members.get(classname, None)
        if isinstance(classfile, Alias):
            classfile = classfile.target

        for member in path.iterdir():
            if member.is_file() and member.suffix == MFILE_SUFFIX and member != classfile:
                if member.name == CONTENTS_FILE and object.docstring is None:
                    contentsfile = self._collect_path(member)
                    object.docstring = contentsfile.docstring
                else:
                    if member not in self._paths_collection._objects:
                        logger.warning(f"Path not found in collection (class member): {member}")
                        raise KeyError(f"Path not found in collection: {member}")
                    method = self._paths_collection._objects[member].target
                    if method is not None and isinstance(method, Function):
                        method.parent = classfile
                        object.members[method.name] = method
        if object.docstring is None:
            object.docstring = self._collect_readme_md(path, object)

        if classfile is not None:
            # Copy classfile members into class folder and vice versa
            classfile.parent = None
            if not isinstance(classfile, Class):
                raise TypeError(f"Class folder class {classfile.path} must be a Class object")
            object.classfile = classfile
            classfile_members = {k: m for k, m in classfile.members.items()}
            classfile.members.update(
                {k: m for k, m in object.members.items() if m is not classfile}
            )
            object.members.update(classfile_members)
            object.members.pop(classfile.path)
            if classfile.docstring is not None:
                object.docstring = classfile.docstring
            elif object.docstring is not None:
                classfile.docstring = object.docstring
        return object

    def _collect_namespace(self, path: Path) -> Namespace:
        name = self.name[1:].split(".")[-1]
        object = Namespace(name, filepath=path, paths_collection=self._paths_collection)
        self._collect_directory(path, object, set_parent=True)
        return object

    def _collect_folder(self, path: Path) -> Folder:
        name = path.stem
        object = Folder("/" + name, filepath=path, paths_collection=self._paths_collection)
        self._collect_directory(path, object, set_parent=False)
        return object

    def _collect_readme_md(self, path, parent: PathType) -> Docstring | None:
        if (path / "README.md").exists():
            readme = path / "README.md"
        elif (path / "readme.md").exists():
            readme = path / "readme.md"
        else:
            return None

        with open(readme, "r", encoding="utf-8", errors="replace") as file:
            content = file.read()

        return Docstring(content, parent=cast(GriffeObject | None, parent))


class LinesCollection:
    """A simple dictionary containing the modules source code lines."""

    def __init__(self) -> None:
        """Initialize the collection."""
        self._data: dict[Path, list[str]] = {}

    def __getitem__(self, key: Path) -> list[str]:
        """Get the lines of a file path."""
        return self._data[key]

    def __setitem__(self, key: Path, value: list[str]) -> None:
        """Set the lines of a file path."""
        self._data[key] = value

    def __contains__(self, item: Path) -> bool:
        """Check if a file path is in the collection."""
        return item in self._data

    def __bool__(self) -> bool:
        """A lines collection is always true-ish."""
        return True

    def keys(self) -> KeysView:
        """Return the collection keys.

        Returns:
            The collection keys.
        """
        return self._data.keys()

    def values(self) -> ValuesView:
        """Return the collection values.

        Returns:
            The collection values.
        """
        return self._data.values()

    def items(self) -> ItemsView:
        """Return the collection items.

        Returns:
            The collection items.
        """
        return self._data.items()


class PathsCollection:
    """
    PathsCollection is a class that manages a collection of MATLAB paths and their corresponding objects.

    Attributes:
        config (Mapping): Configuration settings for the PathsCollection.
        lines_collection (LinesCollection): An instance of LinesCollection for managing lines.

    Args:
        matlab_path (Sequence[str | Path]): A list of strings or Path objects representing the MATLAB paths.
        recursive (bool, optional): If True, recursively adds all subdirectories of the given paths to the search path. Defaults to False.
        working_directory (Path | None, optional): The path to the configuration file. Defaults to None.

    Methods:
        members() -> dict:
            Returns a dictionary of members with their corresponding objects.

        resolve(identifier: str, config: Mapping = {}) -> Object | None:
            Resolves the given identifier to a object object.

        update_object(object: Object, config: Mapping) -> Object:
            Updates the given object object with the provided configuration.

        addpath(path: str | Path, to_end: bool = False, recursive: bool = False) -> list[Path]:
            Adds a path to the search path.

        rmpath(path: str | Path, recursive: bool = False) -> list[Path]:
            Removes a path from the search path and updates the namespace and database accordingly.

    """

    is_collection = True
    """Marked as collection to distinguish from objects."""

    def __init__(
        self,
        matlab_path: Sequence[str | Path] = [],
        recursive: bool = False,
        working_directory: Path = Path.cwd(),
        parse_live_scripts: bool = False,
        _local: bool = False,
        parser_config: ParserConfig | None = None,
    ):
        """
        Initialize an instance of PathsCollection.

        Args:
            matlab_path (list[str | Path]): A list of strings or Path objects representing the MATLAB paths.
            recursive (bool): Whether to add the paths recursively
            working_directory: (Path | None)
            parse_live_scripts (bool): If True, ``.mlx`` live script files are
                included in the collection and parsed into
                :class:`~maxx.objects.LiveScript` objects.  Defaults to
                ``False`` because live scripts are not callable like functions
                and may be large binary files.
            parser_config (ParserConfig | None): Configuration for parsing MATLAB files.
                If None, default configuration is used.
        Raises:
            TypeError: If any element in matlab_path is not a string or Path object.
        """
        for path in matlab_path:
            if not isinstance(path, (str, Path)):
                logger.error(f"Invalid path type in matlab_path: {type(path)}")
                raise TypeError(f"Expected str or Path, got {type(path)}")

        self._path: deque[Path] = deque()
        # The matlab path from which objects are resolved.
        self._mapping: dict[str, deque[Path]] = defaultdict(deque)
        # The mapping from an identifier to an callable. This is also a deque since callables can be shadowed.
        self._objects: dict[Path, Alias] = {}
        # The mapping from a path to a object. The lazyModel ensures that the file is parsed only when resolved.
        self._members: dict[Path, list[tuple[str, Path]]] = defaultdict(list)
        # Stores which objects and subpaths are added from each added path. Allows for path element to be removed.
        self._folders: dict[Path, Alias] = {}
        # Stores mapping of each directory to a Folder object. Allows for auto-documenting folders.
        self._merged_namespaces: dict[str, Namespace] = {}
        # Cache of freshly-built merged namespaces, keyed by identifier. Each value
        # is a new Namespace holding the union of its contributors; the contributor
        # namespaces themselves are never mutated, so entries can be safely
        # invalidated and rebuilt when the search path changes.
        self._local_collections: dict[Path, PathsCollection] = {}
        # The local or private paths collection on specific directories.
        self._local = _local
        # Indicator for whether the current collection is local
        self._working_directory: Path = working_directory
        # The working directory for the collection.
        self._parse_live_scripts: bool = parse_live_scripts
        # Whether to include .mlx live script files in the collection.
        self._parser_config: ParserConfig = (
            parser_config if parser_config is not None else ParserConfig()
        )
        # Configuration for parsing MATLAB files.
        self.lines_collection = LinesCollection()

        for path in matlab_path:
            self.addpath(Path(path), to_end=True, recursive=recursive)

    @staticmethod
    def as_local_collection(
        path: Path, parser_config: ParserConfig | None = None
    ) -> PathsCollection:
        """
        Create a local PathsCollection for a given path.

        Args:
            path (Path): The path for which to create the local collection.
            parser_config (ParserConfig | None): Configuration for parsing MATLAB files.
                If None, default configuration is used.

        Returns:
            PathsCollection: A new PathsCollection instance for the given path.
        """
        private_dir = path / "private"
        local_collection_path = [private_dir] if private_dir.exists() else []
        collection = PathsCollection(
            local_collection_path,
            recursive=False,
            working_directory=path,
            _local=True,
            parser_config=parser_config,
        )
        collection._path.appendleft(path)
        return collection

    @property
    def members(self) -> dict[str, Any]:
        return {identifier: self._objects[paths[0]] for identifier, paths in self._mapping.items()}

    def get_member(self, identifier: str, working_directory: Path | None = None) -> Any:
        if (
            working_directory is not None
            and working_directory in self._local_collections
            and identifier in self._local_collections[working_directory]
        ):
            return self._local_collections[working_directory][identifier]
        return self[identifier]

    def get_path(self, identifier: str) -> Path | None:
        if identifier in self._mapping:
            return self._mapping[identifier][0]
        else:
            return None

    def __contains__(self, identifier: str) -> bool:
        """
        Check if the identifier exists in the collection.

        Args:
            identifier (str): The identifier to check.

        Returns:
            bool: True if the identifier exists, False otherwise.
        """
        try:
            return self.__getitem__(identifier) is not None
        except KeyError:
            return False

    def _resolve_merged(self, identifier: str) -> Any:
        """Resolve an identifier from ``_mapping``, merging duplicate namespaces.

        A MATLAB package (``+pkg``) may be split across several entries on the
        search path; MATLAB treats it as a single package whose members are the
        union of all contributing folders. ``_mapping`` records every
        contributing path, but historically only the first was resolved, so
        members defined solely in the other folders were dropped.

        For namespaces contributed by more than one path this returns a single
        ``Namespace`` whose members are the union of all contributors (recursing
        into nested sub-namespaces). All other object kinds keep the previous
        first-wins behavior.
        """
        members = self._mapping[identifier]
        first = self._objects[members[0]].target

        if not isinstance(first, Namespace) or len(members) == 1:
            return first

        # Return the previously built merge if it is still current. The cache is
        # invalidated by addpath/rmpath, so a hit here always reflects the
        # current search path.
        cached = self._merged_namespaces.get(identifier)
        if cached is not None:
            return cached

        # Build a brand new Namespace holding the union of every contributor.
        # Contributors are treated as immutable: their members are copied into
        # the fresh namespace rather than folded into the first contributor.
        # This keeps each root's namespace pristine so that adding or removing a
        # root can be reflected simply by rebuilding this cache entry.
        merged = Namespace(
            first.name,
            filepath=first.filepath if isinstance(first, PathMixin) else None,
            paths_collection=self,
        )
        merged.parent = first.parent

        # ``_mapping`` may list the same path many times (a namespace is
        # re-registered on each subsequent addpath call); dedupe on the path so
        # no redundant merging occurs.
        seen_paths: set[Path] = set()
        for extra_path in members:
            if extra_path in seen_paths:
                continue
            seen_paths.add(extra_path)
            extra = self._objects[extra_path].target
            # Every entry under a namespace identifier is itself a namespace
            # (only namespaces carry the ``+`` path prefix used as the mapping
            # key), so this guard never fails; it exists purely to narrow the
            # type for the merge call.
            if isinstance(extra, Namespace):  # pragma: no branch
                self._merge_namespace_into(merged, extra)

        self._merged_namespaces[identifier] = merged
        return merged

    def _merge_namespace_into(self, target: Namespace, other: Namespace) -> None:
        """Fold members of ``other`` into ``target`` (recursively for
        sub-namespaces), keeping the existing definition on name clashes.

        ``target`` is expected to be a freshly-built merge namespace, never one
        of the immutable contributor namespaces. When two contributors provide
        the same sub-namespace, a new merged sub-namespace is created so the
        contributors are left untouched.

        Mirrors MATLAB path precedence: a package split across paths is the
        union of its members, and genuine same-name clashes resolve first-wins,
        silently.
        """
        if target.docstring is None and other.docstring is not None:
            target.docstring = Docstring(
                other.docstring.value,
                lineno=other.docstring.lineno,
                endlineno=other.docstring.endlineno,
                parent=cast(GriffeObject | None, target),
                parser=other.docstring.parser,
                parser_options=other.docstring.parser_options,
            )

        for name, member in other.members.items():
            member_obj = member.target if isinstance(member, Alias) else member
            if name not in target.members:
                if isinstance(member_obj, Namespace):
                    # Copy into a fresh sub-namespace so the contributor's own
                    # namespace is never mutated by a later merge.
                    sub = Namespace(
                        member_obj.name,
                        filepath=member_obj.filepath if isinstance(member_obj, PathMixin) else None,
                        paths_collection=self,
                    )
                    sub.parent = target
                    self._merge_namespace_into(sub, member_obj)
                    target.members[name] = sub
                else:
                    target.members[name] = member
                continue
            existing = target.members[name]
            existing_obj = existing.target if isinstance(existing, Alias) else existing
            if (
                isinstance(existing_obj, Namespace)
                and isinstance(member_obj, Namespace)
                and existing_obj is not member_obj
            ):
                self._merge_namespace_into(existing_obj, member_obj)
            # else: real name clash -> keep first-wins silently.

    def __getitem__(self, identifier: str) -> Any:
        """
        Resolve an identifier to a Object object.

        This method attempts to resolve a given identifier to a corresponding
        Object object using the internal mapping and objects. If the identifier
        is not found directly, it will attempt to resolve it by breaking down the
        identifier into parts and resolving each part recursively.

        Args:
            identifier (str): The identifier to resolve.

        Returns:
            Object or None: The resolved Object object if found, otherwise None.
        """

        # Find in global database
        if identifier in self._mapping:
            object = self._resolve_merged(identifier)

        elif "/" in identifier:
            absolute_path = (self._working_directory / Path(identifier)).resolve()
            if absolute_path.exists():
                if absolute_path.suffix:
                    path, member = absolute_path.parent, absolute_path.stem
                else:
                    path, member = absolute_path, None
                folder = self._folders.get(path, None)

                if folder is not None:
                    # Get folder object
                    object = folder.target

                    if isinstance(object, Folder) and member is not None:
                        # Get member from folder
                        item = object.members.get(member, None)
                        if item is not None:
                            if isinstance(item, Alias):
                                object = item.target
                            else:
                                object = item
                        else:
                            object = None
                else:
                    object = None
            else:
                object = None

        else:
            object = None
            name_parts = identifier.split(".")
            if len(name_parts) > 1:
                base = self.get_member(".".join(name_parts[:-1]))
                if base is None or name_parts[-1] not in base.members:
                    object = None
                else:
                    object = base.members[name_parts[-1]]
            else:
                object = None

        if isinstance(object, Alias):
            return object.target
        return object

    def addpath(self, path: str | Path, to_end: bool = False, recursive: bool = False):
        """
        Add a path to the search path.

        Args:
            path (str | Path): The path to be added.
            to_end (bool, optional): Whether to add the path to the end of the search path. Defaults to False.

        Returns:
            list[Path]: The previous search path before adding the new path.
        """
        if isinstance(path, str):
            path = Path(path)

        if path in self._path:
            self._path.remove(path)

        if to_end:
            self._path.append(path)
            logger.info(f"Added path to end: {path}")
        else:
            self._path.appendleft(path)
            logger.info(f"Added path to start: {path}")

        new_members: list[Path] = []
        for member in _PathGlobber(
            path, recursive=recursive, parse_live_scripts=self._parse_live_scripts
        ):
            object = Alias(member.stem, target=_PathResolver(member, self))
            self._objects[member] = object
            new_members.append(member)

        for member in new_members:
            object = self._objects[member]
            if (CLASSFOLDER_PREFIX + member.stem) == member.parent.name:
                # skip class file in class folder, this member is added via the class folder
                continue

            if member.is_dir() and member.stem[0] not in FOLDER_PREFIXES:
                self._folders[member] = object
            else:
                self._mapping[object.path].append(member)
                self._members[path].append((object.path, member))

            if not self._local and member.is_file():
                if member.parent not in self._local_collections:
                    self._local_collections[member.parent] = PathsCollection.as_local_collection(
                        member.parent, parser_config=self._parser_config
                    )
                local_collection = self._local_collections[member.parent]
                local_collection._objects[member] = object
                local_collection._mapping[member.stem].append(member)

        for member, collection in self._local_collections.items():
            if member.stem[0] == CLASSFOLDER_PREFIX:
                object = self._objects[member]
                for name, child in collection.members.items():
                    if name not in object.members:
                        object.members[name] = child

        # A new root may add members to any namespace; drop cached merges so
        # they are rebuilt from the current (immutable) contributors on next
        # lookup, incorporating members contributed by this path.
        self._merged_namespaces.clear()

    def rmpath(self, path: str | Path, recursive: bool = False):
        """
        Removes a path from the search path and updates the namespace and database accordingly.

        Args:
            path (str | Path): The path to be removed from the search path.
            recursive (bool, optional): If True, recursively removes all subdirectories of the given path from the search path. Defaults to False.

        Returns:
            list[Path]: The previous search path before the removal.

        """
        if isinstance(path, str):
            path = Path(path)

        if path not in self._path:
            logger.warning(f"Attempted to remove path not in search path: {path}")
            return list(self._path)

        self._path.remove(path)
        logger.info(f"Removed path: {path}")

        for name, member in self._members.pop(path):
            self._mapping[name].remove(member)
            if not self._mapping[name]:
                del self._mapping[name]
            self._objects.pop(member)

        if path in self._local_collections:
            self._local_collections.pop(path)

        # Removing a root can strip members from a still-present namespace; drop
        # cached merges so the next lookup rebuilds them from the remaining
        # (immutable) contributors, without the removed root's members.
        self._merged_namespaces.clear()

        if recursive:
            for subdir in [item for item in self._path if _is_subdirectory(path, item)]:
                self.rmpath(subdir, recursive=False)


def _is_subdirectory(parent_path: Path, child_path: Path) -> bool:
    """
    Check if a path is a subdirectory of another path.

    Args:
        parent_path: The potential parent directory path.
        child_path: The potential subdirectory path.

    Returns:
        True if child_path is a subdirectory of parent_path, False otherwise.
    """
    try:
        child_path.relative_to(parent_path)
    except ValueError:
        return False
    else:
        return True
