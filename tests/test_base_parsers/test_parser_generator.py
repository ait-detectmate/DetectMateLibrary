from pathlib import Path

import msgpack
import pytest
from detectmateperformance.match_tree import TreeMatcher
from detectmateperformance.types_ import LogTemplates

import detectmatelibrary.schemas as sc
from detectmatelibrary.bases.base_parsers import ParserStateLoadError
from detectmatelibrary.bases.base_parsers.parser_generator import (
    BinaryManager,
    ParserGenerator,
    ParserGeneratorConfig,
    _found_ratio,
)
from detectmatelibrary.parsers.drain import DrainConfig, DrainParser


class TestBinaryManager:
    @pytest.mark.parametrize("values", [[], ["job <*> finished", "café opened"]], ids=["empty", "templates"])
    def test_binary_file_round_trip(self, tmp_path: Path, values: list[str]) -> None:
        path = tmp_path / "templates.bin"
        path.write_bytes(b"previous file contents" * 4)

        BinaryManager.values2bfile(values, path)

        assert path.read_bytes() == BinaryManager.values2binary(values)
        assert BinaryManager.filel2values(path) == values

    def test_failed_write_preserves_previous_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "templates.bin"
        previous_binary = BinaryManager.values2binary(["previous event"])
        path.write_bytes(previous_binary)
        write_bytes = Path.write_bytes

        def write_partial(file_path: Path, data: bytes) -> int:
            write_bytes(file_path, data[:1])
            raise OSError("disk full")

        monkeypatch.setattr(Path, "write_bytes", write_partial)
        with pytest.raises(OSError, match="disk full"):
            BinaryManager.values2bfile(["new event"], path)

        assert path.read_bytes() == previous_binary
        assert list(tmp_path.iterdir()) == [path]


class TestParserGeneratorExportState:
    def test_export_state_returns_messagepack_bytes(self) -> None:
        templates = ["job <*> finished"]
        parser = ParserGenerator()
        parser.set_templates(templates)

        assert parser.export_state() == msgpack.packb(templates, use_bin_type=True)

    def test_export_state_creates_missing_parent_directories(self, tmp_path: Path) -> None:
        parser = ParserGenerator()
        parser.set_templates(["job <*> finished"])
        path = tmp_path / "snapshots" / "drain" / "templates.bin"

        assert parser.export_state(path) is None
        assert path.read_bytes() == parser.to_binary()

    def test_export_before_training_finishes_warns_and_preserves_snapshot(self, tmp_path: Path) -> None:
        path = tmp_path / "templates.bin"
        saved_snapshot = msgpack.packb(["previous event"], use_bin_type=True)
        path.write_bytes(saved_snapshot)
        parser = DrainParser(config=DrainConfig(data_use_training=2))
        parser.process(sc.LogSchema({"log": "job finished"}))

        with pytest.warns(UserWarning, match="no templates"):
            assert parser.export_state(str(path)) is None

        assert path.read_bytes() == saved_snapshot

    def test_state_round_trip_at_fsspec_uri(self) -> None:
        uri = "memory://parser_generator_tests/templates.bin"
        source = ParserGenerator()
        source.set_templates(["job <*> finished"])
        restored = ParserGenerator()

        assert source.export_state(uri) is None
        restored.import_state(uri)
        assert restored.get_templates() == source.get_templates()


class TestParserGeneratorImportState:
    @pytest.mark.parametrize("from_file", [False, True], ids=["bytes", "file"])
    def test_import_state_restores_templates_for_parsing(self, tmp_path: Path, from_file: bool) -> None:
        templates = ["login <*> failed", "job <*> finished"]
        snapshot = msgpack.packb(templates, use_bin_type=True)
        state: Path | bytes = snapshot
        if from_file:
            state = tmp_path / "templates.bin"
            state.write_bytes(snapshot)
        parser = ParserGenerator()
        parser.set_templates(["previous event"])

        parser.import_state(state)

        parsed = parser.process(sc.LogSchema({"log": "job alpha finished"}))
        assert isinstance(parsed, sc.ParserSchema)
        assert parser.get_templates() == templates
        assert parsed["eventID"] == 1
        assert parsed["template"] == "job <*> finished"
        assert list(parsed["variables"]) == ["alpha"]

    def test_import_empty_state_clears_templates(self) -> None:
        snapshot = ParserGenerator().export_state()
        parser = ParserGenerator()
        parser.set_templates(["previous event"])

        assert snapshot == b""
        parser.import_state(snapshot)
        assert parser.get_templates() == []

    @pytest.mark.parametrize("payload", [{"event": 0}, [1]], ids=["non-list", "non-string"])
    def test_import_invalid_state_preserves_templates(self, payload: object) -> None:
        parser = ParserGenerator()
        parser.set_templates(["previous event"])

        with pytest.raises(ValueError, match="template strings"):
            parser.import_state(msgpack.packb(payload, use_bin_type=True))

        assert parser.get_templates() == ["previous event"]

    @pytest.mark.parametrize(
        "snapshot",
        [b"\xc1", msgpack.packb({"event": 0})],
        ids=["invalid-messagepack", "invalid-templates"],
    )
    def test_import_corrupt_file_reports_path_and_preserves_templates(
        self, tmp_path: Path, snapshot: bytes
    ) -> None:
        path = tmp_path / "templates.bin"
        path.write_bytes(snapshot)
        parser = ParserGenerator()
        parser.set_templates(["previous event"])

        with pytest.raises(ParserStateLoadError) as error:
            parser.import_state(path)

        assert str(path) in str(error.value)
        assert error.value.__cause__ is not None
        assert parser.get_templates() == ["previous event"]


class TestParserGeneratorTrainingAfterImport:
    def test_stop_training_without_logs_preserves_imported_event(self) -> None:
        parser = DrainParser(config=DrainConfig(data_use_training=4))
        templates = ["disk <*> full"]
        parser.import_state(msgpack.packb(templates, use_bin_type=True))

        parser.update_state("stop_training")
        parsed = parser.process(sc.LogSchema({"log": "disk root full"}))

        assert parser.get_templates() == templates
        assert isinstance(parsed, sc.ParserSchema)
        assert parsed["eventID"] == 0

    def test_training_appends_new_templates_after_imported_events(self, tmp_path: Path) -> None:
        parser = DrainParser(config=DrainConfig(depth=1, data_use_training=3))
        templates = ["login <*> failed", "disk <*> full"]
        snapshot = tmp_path / "templates.bin"
        snapshot.write_bytes(msgpack.packb(templates, use_bin_type=True))
        parser.import_state(str(snapshot))

        for log in ("disk root full", "disk data full", "boot complete"):
            parser.process(sc.LogSchema({"log": log}))
        restored = parser.process(sc.LogSchema({"log": "disk home full"}))
        learned = parser.process(sc.LogSchema({"log": "boot complete"}))

        assert parser.get_templates() == [*templates, "boot complete"]
        assert isinstance(restored, sc.ParserSchema)
        assert isinstance(learned, sc.ParserSchema)
        assert restored["eventID"] == 1
        assert learned["eventID"] == 2


class TestBaseParser:
    def test_not_ration_found(self):
        tree_matcher = TreeMatcher(LogTemplates(["hello there <*> kenobi"]))

        logs = ["hello there general kenobi", "akuna matata"]
        assert 0.5 == _found_ratio(logs, tree_matcher)

        logs = ["hello there general kenobi"]
        assert 0. == _found_ratio(logs, tree_matcher)

    def test_apply_format_variable(self):
        parser = ParserGenerator("test", config=ParserGeneratorConfig(
            log_format="<Ignore> - <Content>", data_use_training=1
        ))

        parser.process(sc.LogSchema({"log": "abcsd - this is the content", "logID": "A"}))
        assert parser.parser_gen.buffer == ["this is the content"]

    def test_apply_format_variable_conf(self):
        parser = ParserGenerator("test", config=ParserGeneratorConfig(
            log_format="<Ignore> - <Content>", data_use_configure=2, auto_config=True
        ))

        parser.process(sc.LogSchema({"log": "abcsd - this is the content", "logID": "A"}))
        assert parser.config_buffer == ["this is the content"]

    def test_auto_configuration_applies_tuned_settings_to_training(self):
        autotuned = DrainParser(config=DrainConfig(
            depth=2, auto_config=True, data_use_configure=2, data_use_training=1,
            Finetune=[["depth", [1]]],
        ))
        manual = DrainParser(config=DrainConfig(depth=1, data_use_training=3))

        for log in ("job alpha finished", "job beta finished", "job alpha finished"):
            autotuned.process(sc.LogSchema({"log": log}))
            manual.process(sc.LogSchema({"log": log}))

        parsed = autotuned.process(sc.LogSchema({"log": "job gamma finished"}))
        manual.process(sc.LogSchema({"log": "job gamma finished"}))

        assert autotuned.config.depth == 1
        assert autotuned.get_templates() == manual.get_templates() == ["job <*> finished"]
        assert parsed["template"] == "job <*> finished"
