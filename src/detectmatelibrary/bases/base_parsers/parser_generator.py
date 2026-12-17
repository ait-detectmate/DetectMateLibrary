import warnings
from os import PathLike, fspath
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, cast

import fsspec
import msgpack
from detectmateperformance._iparser import IParser
from detectmateperformance.match_tree import TreeMatcher
from detectmateperformance.types_ import LogTemplates
from fsspec.implementations.local import LocalFileSystem
from pydantic import Field

from detectmatelibrary import schemas
from detectmatelibrary.common._core_op._fed_component import FedOperations
from detectmatelibrary.common.parser import CoreParser, CoreParserConfig
from detectmatelibrary.utils.finetune import Combinations


class ParserGeneratorConfig(CoreParserConfig):
    method_type: str = Field(default="gen_parser", description="Indicates what type of method it is.")

    reset_in_post_train: bool = Field(
        default=False, description="Clear buffered training logs after generating templates."
    )

    Finetune: list[list[str | list[Any]]] = Field(
        default=[],
        description="Candidate [parameter, values] pairs for automatic configuration.",
    )


def _found_ratio(logs: list[str], tree_matcher: TreeMatcher) -> float:
    results = tree_matcher.match_batch(logs).get_all_templates()

    score = 0.0
    for template in results:
        if "template not found" == template:
            score += 1.0

    return score / len(results)


def _get_best_config(
    logs: list[str],
    config: ParserGeneratorConfig,
    init_parser: Callable[[ParserGeneratorConfig], IParser],
) -> ParserGeneratorConfig:

    found_ratio: list[float] = []
    length: list[int] = []

    for config in (comb := Combinations(config))():  # type: ignore
        parser = init_parser(config)
        for input_ in logs:
            parser.add(input_)
        tree_matcher = parser.generate()

        found_ratio.append(_found_ratio(logs, tree_matcher))
        length.append(len(tree_matcher))

    n = max(length)
    for le, sc in zip(length, found_ratio):
        comb.add_value((float(le) / n) + sc)

    new_config: ParserGeneratorConfig = comb.get_best()  # type: ignore
    return new_config


class ParserStateLoadError(ValueError):
    """Raised when a parser snapshot file contains invalid template data."""


class BinaryManager:
    @staticmethod
    def values2binary(values: list[str]) -> bytes:
        if not values:
            return b""
        binary: bytes = msgpack.packb(values, use_bin_type=True)
        return binary

    @staticmethod
    def values2bfile(
        values: list[str], path: str | PathLike[str], storage_options: dict[str, Any] | None = None
    ) -> None:
        binary = BinaryManager.values2binary(values)
        fs, filename = fsspec.url_to_fs(path, **(storage_options or {}))
        if not isinstance(fs, LocalFileSystem):
            fs.pipe_file(filename, binary)
            return

        destination = Path(filename)
        if fs.storage_options.get("auto_mkdir", True):
            destination.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=destination.parent) as temp_dir:
            snapshot = Path(temp_dir) / destination.name
            snapshot.write_bytes(binary)
            snapshot.replace(destination)

    @staticmethod
    def binary2values(binary: bytes) -> list[str]:
        values: object = msgpack.unpackb(binary, raw=False) if binary else []
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError("Parser state must contain a list of template strings")
        return cast(list[str], values)

    @staticmethod
    def filel2values(path: str | PathLike[str], storage_options: dict[str, Any] | None = None) -> list[str]:
        fs, filename = fsspec.url_to_fs(path, **(storage_options or {}))
        binary = cast(bytes, fs.cat_file(filename))
        try:
            return BinaryManager.binary2values(binary)
        except (ValueError, msgpack.UnpackException) as exc:
            detail = str(exc) or "invalid MessagePack data"
            raise ParserStateLoadError(f"Cannot load parser snapshot at {fspath(path)} ({detail})") from exc


class ParserGenerator(CoreParser):
    def __init__(
        self,
        name: str = "ParerGenerator",
        config: ParserGeneratorConfig | dict[str, Any] = ParserGeneratorConfig(),
    ) -> None:

        if isinstance(config, dict):
            config = ParserGeneratorConfig.from_dict(config, name)

        super().__init__(name=name, config=config)
        self.config: ParserGeneratorConfig

        self.parser_gen = self.init_parser(config=config)
        self.tree_match: TreeMatcher | None = None
        self._imported_templates: tuple[str, ...] = ()

        self.config_buffer: list[str] = []

    # ---- Standard parser methods ----------------------------------
    def configure(self, input_: schemas.LogSchema) -> None:  # type: ignore
        _, content = self._format_log(input_["log"])
        self.config_buffer.append(content)

    def set_configuration(self) -> None:
        config = _get_best_config(
            self.config_buffer, config=self.config, init_parser=self.init_parser
        )
        self.parser_gen = self.init_parser(config)
        self.config = config
        self.config_buffer = []

    def train(self, input_: schemas.LogSchema) -> None:  # type: ignore
        _, content = self._format_log(input_["log"])
        self.parser_gen.add(content)

    def post_train(self) -> None:
        if len(self.parser_gen) == 0:
            return

        matcher = self.parser_gen.generate()
        if self._imported_templates:
            new_templates = dict.fromkeys(matcher.get_templates(False))
            for template in self._imported_templates:
                new_templates.pop(template, None)
            matcher = TreeMatcher(LogTemplates([*self._imported_templates, *new_templates]))
        self.tree_match = matcher
        if self.config.reset_in_post_train:
            self.parser_gen.reset()

    def parse(self, input_: schemas.LogSchema, output_: schemas.ParserSchema) -> None:
        if self.tree_match is None:
            output_["eventID"] = -1
            output_["template"] = "templates not yet generated"
        else:
            parsed = self.tree_match.match_log(input_["log"], get_var=True)[0]

            output_["eventID"] = parsed["EventID"]
            output_["variables"].extend(parsed["ParamList"])
            output_["template"] = parsed["Template"]

    # ---- Methods only part of parser generator ----------------------------------
    def init_parser(self, config: ParserGeneratorConfig) -> IParser:
        """Override this method to construct the parser for the given
        configuration."""
        return IParser()

    def get_templates(self) -> list[str]:
        return self.tree_match.get_templates(False) if self.tree_match is not None else []

    def set_templates(self, templates: list[str]) -> None:
        self.tree_match = TreeMatcher(LogTemplates(templates))
        self._imported_templates = ()

    # ---- Federation methods ----------------------------------------------------
    def aggregate_strategy(self, components: set[FedOperations]) -> None:
        parsers = cast(set[ParserGenerator], components)
        templates = sorted({
            template for parser in parsers for template in parser.get_templates()
        })
        for parser in parsers:
            parser.set_templates(templates)

    def to_binary(self) -> bytes:
        return BinaryManager.values2binary(self.get_templates())

    def load_binary(self, binary: bytes) -> None:
        self.set_templates(BinaryManager.binary2values(binary))

    # ---- Import/Export methods --------------
    def import_state(
        self, path: str | PathLike[str] | bytes, storage_options: dict[str, Any] | None = None
    ) -> None:
        """Restore the template matcher from a file or binary snapshot."""
        if isinstance(path, bytes):
            self.load_binary(path)
        else:
            self.set_templates(BinaryManager.filel2values(path, storage_options))
        self._imported_templates = tuple(self.get_templates())

    def export_state(
        self, path: str | PathLike[str] | None = None, storage_options: dict[str, Any] | None = None
    ) -> bytes | None:
        """Save the templates to a file or return them as bytes."""
        if path is None:
            return self.to_binary()

        templates = self.get_templates()
        if not templates:
            warnings.warn(f"Skipping state export for {self.name} because it has no templates.", stacklevel=2)
            return None

        BinaryManager.values2bfile(templates, path, storage_options)
        return None
