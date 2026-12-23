# AGENTS.md

This file provides guidance when working with code in this repository.

## Code Quality

Generate code following this criteria:
- Go one topic at the time, create the test first and the do the code.
- Write explainable code that self explain by itself with only the need of minimal comments.
- Classes should not be super classes, divide classes by topics everytime you can.
- Classes should fit in the screen (around 50 lines), big methods should be split from there.
- Functions outsite classes should not be bigger than 30 lines.
- Always follow SOLID principles.

Generate test criteria:
- Unit test must be separated by concept and the names of the test must describe the test topic.
- When the task is finish check wiht test coverage to make sure we are in an aceptable level (>90 %).
- Redundant tests must be delete it:
      * if something was already in a parent class and the code was not modify in the child it should not be tested again.
      * if something is tested in the child but it belongs to the parent class, the test should be move to the parent class.
- Avoid creating slow tests as much as possible.

Steps to follow, everytime you move to a new step let the user know:
- 1) Divide the task in different subtaks, notify me of the subtask and add them in a list.
- 2) Generate the unit test of the subtaks, follow test criteria.
- 3) Generate the code for the subtask following the code criteria.
- 4) Go to 1) to do the same  for the next subtask
- 5) When all subtasks finish, refactor code to make it more cleaner and compact.
- 6) Remove redundant unitests that where create in the task.
- 7) Check the documentation and update it.
- 8) Let the user know improvement suggestions when you finish doint all the tasks.

Pre-commit hooks enforce:
- **mypy** strict mode
- **flake8** linting, **autopep8** formatting (max line 110)
- **bandit** security checks, **vulture** dead-code detection (70% threshold)
- **docformatter** docstring style

Python 3.12 is required (see `.python-version`).

## Project Overview

DetectMateLibrary is a Python library for log processing and anomaly detection. It provides composable, stream-friendly components (parsers and detectors) that communicate via Protobuf-based schemas. The library is designed for both single-process and microservice deployments.

## Development Commands

```bash
# Install dependencies and pre-commit hooks
uv sync --dev
uv run prek install

# Run tests
uv run pytest -q
uv run pytest -s                                      # verbose with stdout
uv run pytest --cov=. --cov-report=term-missing       # with coverage
uv run pytest tests/test_foo.py                       # single test file

# Run linting/formatting (all pre-commit hooks)
uv run prek run -a

# Recompile Protobuf (only if schemas.proto is modified)
protoc --proto_path=src/detectmatelibrary/schemas/protobuf/ \
  --python_out=src/detectmatelibrary/schemas/protobuf/ \
  src/detectmatelibrary/schemas/protobuf/schemas.proto

# Scaffold a new component workspace. Set --type to parser or detector.
mate create --type parser --name MyParser --dir ./my_parser
```

Service compatibility is checked by the DetectMateWorkspace Ecosystem check on every PR: it runs the DetectMateService tests against this Library. Run it locally from a DetectMateWorkspace clone with `uv run ws suite service`.

## Architecture

### Data Flow

```
Raw Logs → Parser → ParserSchema → Detector → DetectorSchema (Alerts)
```

All data flows through typed Protobuf-backed schema objects. Components are stateful and support an optional training phase before detection.

### Core Abstractions (`src/detectmatelibrary/common/`)

- **`CoreComponent`** — base class managing buffering, ID generation, and training state
  - **`CoreParser(CoreComponent)`** — parse raw logs into `ParserSchema`
  - **`CoreDetector(CoreComponent)`** — detect anomalies in `ParserSchema`, emit `DetectorSchema`
- **`CoreConfig`** / **`CoreParserConfig`** / **`CoreDetectorConfig`** — Pydantic-based configuration hierarchy (`extra="forbid"`)

#### Component Lifecycle (FitLogic)

Each `process()` call passes through a state machine controlled by config fields:

| Config field | Meaning |
|---|---|
| `data_use_configure` | How many items to run through `configure()` before training. `None` = skip. |
| `data_use_training` | How many items to run through `train()` before detection. `None` = skip. |

Phases in order: **CONFIGURE → TRAIN → DETECT** (phases are skipped when the corresponding field is `None`).

State control enums allow overriding automatic transitions: `TrainState.KEEP_TRAINING` / `STOP_TRAINING` and `EnumState.KEEP` / `STOP_CONFIGURE` on the component's `fit_logic`.

#### CoreDetectorConfig: EventsConfig

Detectors use a nested `events` structure to select which variables to track per event ID, plus `global_instances` for event-ID-independent variables (e.g., hostname, level):

```yaml
detectors:
  MyDetector:
    method_type: new_value_detector
    auto_config: false          # true = auto-discover variables from training data
    persist:                    # tracker detectors only — omit to disable state saving
      path: ./state             # base path; detector name is appended automatically
      interval_seconds: 300     # save every N seconds
      events_until_save: null   # also save after N ingested events (null = disabled)
      auto_load: false          # restore saved state on construction
      storage_options: {}       # fsspec credentials (S3, Azure, GCS, etc.)
    events:
      login_failure:            # named event ID (string) or integer EventID
        instance_label:         # arbitrary instance name
          params: {}
          variables:
            - pos: pid          # named wildcard label OR integer position in ParserSchema.variables[]
              name: pid
          header_variables:
            - pos: Type         # key in ParserSchema.headerVariables{}
              params: {}
    global:                     # event-ID-independent instances (GLOBAL_EVENT_ID = "*")
      global_monitor:
        header_variables:
          - pos: Level
            params: {}
```

Named event IDs (strings) and named variable positions require templates loaded from a CSV with an `EventId` column. Call `TemplateMatcher.compile_detector_config(config)` to resolve names to integers at setup time.

Use `generate_detector_config()` (`src/detectmatelibrary/common/_config/_compile.py`) to build this programmatically:

```python
from detectmatelibrary.common._config import generate_detector_config

config = generate_detector_config(
    variable_selection={1: ["var_0", "var_1"]},
    detector_name="MyDetector",
    method_type="new_value_detector",
)
```

Load/save configs via `BasicConfig.from_dict(d, method_id=...)` and `.to_dict(method_id=...)` for YAML round-trip compatibility.

After training completes, variable detectors with `auto_config=False` automatically call `validate_config_coverage()` (`src/detectmatelibrary/bases/base_detectors/variable_detector.py`, from `VariableDetector.post_train`), which logs warnings when configured EventIDs or variable positions were never observed in training data. This catches config/data mismatches early — check logs after the training phase when adding new detector configs.

### Base detectors (`src/detectmatelibrary/bases/base_detectors/`)

A layer between `common/` and `detectors`, imported as `from detectmatelibrary.bases.base_detectors import ...`:

- **`TrackerDetector(CoreDetector)`** — manages detector persistence. Builds the `EventPersistency` stores (`persistency`, `auto_conf_persistency`), starts the `persist:` saver, and implements `export_state`/`import_state` and the federation hooks `to_binary`, `load_binary`, and `aggregate_strategy`. `TrackerDetectorConfig` adds `persist`.
  - **`VariableDetector(TrackerDetector)`** — per-variable model detectors (NewValue, Combo, MissingValue, Charset, ValueRange, BigramFrequency).
  - NewEvent, EventSequence and EventCorrelation subclass `TrackerDetector` directly. SCVS and ECVC use `CountVectorDetector`.
- **`DeepLearningDetector(CoreDetector)`** — DeepLog and LogBERT. Rule and Random subclass `CoreDetector`.
  JAX/Flax are imported only by `utils/deep_learning/` models and the `DeeplogDetector`/`LogBertDetector` modules, which `detectors/__init__.py` loads lazily; keep `base_detectors/` (incl. `deeplearning_detector.py`) free of JAX imports. Lazily exported components are listed in their package's `LAZY_METHOD_TYPES` so `selectComponent` can find them (`tests/test_others/test_lazy_imports.py` guards this).

The default `CoreComponent` state methods warn when saving or loading is unsupported. `TrackerDetector` saves detector state to a directory or returns ZIP bytes. `ParserGenerator` (Drain, Brain, and AECID-PG) saves learned templates to a single MessagePack file or returns snapshot bytes. A `persist:` block on a non-tracker detector is a validation error.

Dependency rules: `utils.persistency` is imported only from `utils/persistency/` and `base_detectors/`; `common/` imports neither `base_detectors` nor `detectors`; `base_detectors/` does not import `detectors`; `utils/persistency/` imports none of the three.

### Schema System (`src/detectmatelibrary/schemas/`)

- `BaseSchema` wraps generated Protobuf messages with dict-like access (`schema["field"]`)
- Key schemas: `LogSchema`, `ParserSchema`, `DetectorSchema`
- Support serialization to/from bytes for transport and persistence

### Buffering Modes (`src/detectmatelibrary/utils/data_buffer.py`)

Three modes via `ArgsBuffer` config:

- **NO_BUF** — one item at a time (default)
- **BATCH** — accumulate N items, process as batch
- **WINDOW** — sliding window of size N

### Implementations

- **Parsers** (`src/detectmatelibrary/parsers/`): `JsonParser`, `LogBatcherParser`, `DummyParser`, `MatcherParser` (Drain3 template mining; supports named wildcards `<username>` alongside positional `<*>`)
- **Detectors** (`src/detectmatelibrary/detectors/`): `NewValueDetector`, `NewValueComboDetector`, `RandomDetector`, `DummyDetector`
- **Utilities** (`src/detectmatelibrary/utils/`): `DataBuffer`, `EventPersistency` (used only through `base_detectors.TrackerDetector`), `KeyExtractor`, `TimeFormatHandler`, `IdGenerator`
- Uses the `regex` package (not stdlib `re`) — relevant when writing type annotations or imports involving patterns

## Extending the Library

Implement a custom detector by subclassing `CoreDetector`:

```python
class MyDetectorConfig(CoreDetectorConfig):
    method_type: str = "my_detector"
    my_param: int = 10

class MyDetector(CoreDetector):
    def __init__(self, name="MyDetector", config=MyDetectorConfig()):
        super().__init__(name=name, config=config)

    def train(self, input_: ParserSchema) -> None:
        pass  # optional

    def detect(self, input_: ParserSchema, output_: DetectorSchema) -> bool:
        output_["detectorID"] = self.name
        output_["score"] = 0.0
        return False  # True = anomaly detected
```

The same pattern applies to `CoreParser`. Implement `parse(input_: LogSchema, output_: ParserSchema) -> bool`.

### Wiring persist support into a new detector

A detector that keeps state in `EventPersistency` stores subclasses `TrackerDetector`; it never imports `utils.persistency` or builds stores itself. `TrackerDetector` then provides the stores, the `persist:` block, `export_state`/`import_state` and federation.

**1. Subclass `TrackerDetector` and its config:**

```python
from detectmatelibrary.bases.base_detectors import TrackerDetector, TrackerDetectorConfig

class MyDetectorConfig(TrackerDetectorConfig):
    method_type: str = "my_detector"

class MyDetector(TrackerDetector):
    def __init__(self, name="MyDetector", config=MyDetectorConfig()):
        super().__init__(name=name, config=config)

    def train(self, input_: ParserSchema) -> None:
        self._ingest(input_, variables={...}, event_id=input_["eventID"])
```

Pass tracker kwargs by overriding `_event_data_kwargs()` / `_auto_conf_kwargs()` and build an extra store with `self._new_store()`. Keep `__init__` callable as `MyDetector(name=..., config=...)`. `CoreComponent.from_binary()` constructs the detector and then calls `load_binary()` on it.

**2. Rebuild derived fields in `_sync_from_state()`, and mind the ordering rule:**

Anything computed from the stores (a count vector, a window length) goes in a `_sync_from_state()` override. `TrackerDetector` calls it at the end of `__init__` (after a possible `auto_load`), after `import_state()` or `load_binary()`, and on every component after `aggregate_strategy()`. The first call runs inside `TrackerDetector.__init__`, so declare the fields it uses as class attributes or initialize them before calling `super().__init__()`.

**3. Write only your outputs in `set_configuration()` — never rebuild `self.config`:**

`set_configuration()` must not reassign `self.config` (e.g. via `from_dict()`). Write only what the configure phase produced, then flip `auto_config` off:

```python
def set_configuration(self) -> None:
    variables = {...}  # whatever the configure phase decided
    self.config.events = generate_events_config(variables, self.name)
    self.config.auto_config = False
```

(`EventSequenceDetector` additionally writes `self.config.fixed_window_size`, since its configure phase picks a window length rather than a variable selection; `EventCorrelationDetector` writes `max_dtime`, `max_observations` and `dtime_discard` instead, only where they are `None`.)

Every other field — `persist`, `auto_config_params`, any detector-specific param — is operator input and is left untouched by construction, since nothing here reassigns `self.config`. Rebuilding the config wholesale is what used to drop `persist` (and everything else) silently.


# Git
NEVER include "Co-Authored-By ..." in your commit or PR messages.

Design documents (files under `docs/design/`) must NEVER be committed to the repository.
