# LogBatcher Parser [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/parsers/logbatcher/parser.py)]

LLM-based log parser that infers event templates from raw log messages using any OpenAI-compatible model. No training data or labeled examples are required.

## In/out

Input and output schemas in the pipeline

|            | Schema                        | Description                              |
|------------|-------------------------------|------------------------------------------|
| **Input**  | [LogSchema](../schemas.md)    | Raw log string                           |
| **Output** | [ParserSchema](../schemas.md) | Structured log with template and variables |


|Use train data | Auto-configuration | Needs `events` | Federation | Can store data|
|---|---|---|---|---|
| ✅ | ✅  | ❌  | ❌ | ❌ |

## Installation

`LogBatcherParser` requires the `llm` optional extra:

```console title="Install optional dependencies"
pip install "detectmatelibrary[llm]"
% or with uv
uv sync --extra llm
```

## Overview

`LogBatcherParser` wraps the [LogBatcher](https://github.com/LogIntelligence/LogBatcher) engine (MIT, LogIntelligence 2024) as a `CoreParser`. Parsing proceeds in two phases:

1. **Cache lookup**: the incoming log is matched against previously seen templates using a hash-based exact match followed by a tree-based similarity check. If a match is found, no LLM call is made.
2. **LLM query**: on a cache miss, the log is submitted to the configured model. The returned template is stored in the cache for future reuse.

Variable slots in templates use the `<*>` wildcard notation (e.g. `User <*> logged in from <*>`). Extracted variables are written to `output_["variables"]` in order of appearance.

## Examples

Set up the parser (parsing requires a valid API key):

```python title="Example 1"
--8<-- "docs/examples/parsers/logbatcher_parser.py:basic"
```

Using a local Ollama instance:

```python title="Example 2"
--8<-- "docs/examples/parsers/logbatcher_parser.py:ollama"
```

## Configuration file

The configuration used by the first example above (the Ollama example builds its configuration in Python instead). It sets only what this use case needs; every other parameter keeps its default (see [Configuration arguments](#configuration-arguments)).

```yaml title="Configuration"
--8<-- "docs/examples/parsers/logbatcher_parser.yaml"
```

The same file works unchanged in both places a parser runs:

- **Library**: load it with `yaml.safe_load` and pass the dict as `config=`, as in the example. The key under `parsers:` must match the parser's `name`.
- **[DetectMateService](https://github.com/ait-detectmate/DetectMateService)**: use it as the service's parser configuration.

## Configuration arguments

All parameters this parser accepts, grouped by the YAML block they go in. **Scope** tells whether a parameter is `specific` to this parser or `shared` with other parsers (see the [Parsers overview](../parsers.md#common-parameters-all-parsers)).

<!-- Start arguments -->
??? note "Top level"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `method_type` | string | logbatcher_parser | shared | Indicates what type of method it is. |
    | `auto_config` | boolean | False | shared | Runs the configuration step before the training process. |

???+ note "params"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `model` | string | gpt-4o-mini | specific | Model used to infer templates on cache misses. |
    | `api_key` | string |  | specific | API key for the model provider. |
    | `base_url` | string |  | specific | Base URL of the OpenAI-compatible API. |
    | `batch_size` | integer | 10 | specific | Maximum number of logs sampled for a model request. |
    | `start_id` | integer | 10 | shared | Number used to start the unique ID generator. |
    | `data_use_training` | integer, null | None | shared | Number of logs used for training. None skips training. |
    | `data_use_configure` | integer, null | None | shared | Number of logs used for the configuration step. None skips it. |
    | `use_config_data_as_training` | boolean | True | shared | Reuse configuration records as training data. |
    | `train_buffer_max_records` | integer | 100000 | shared | Configure records kept in memory for training (use_config_data_as_training) before the buffer spills to Parquet files on disk, in parts of this many records. |
    | `train_buffer_dir` | string, null | None | shared | Local directory for the spilled training buffer. None uses the system temp directory (TMPDIR). Each spill goes to a private detectmate-train-* directory, removed after training reads it; a killed process leaves it behind. |
    | `connector_name` | string, null | None | shared | Add a connector to the output schema. |
    | `connector_url` | string, null | None | shared | Set up the URL of the connector for the output schema. |
    | `log_format` | string, null | None | shared | Pattern with named fields such as `<Time>` and `<Content>` for splitting a raw log. |
    | `time_format` | string, null | None | shared | Format used to parse the timestamp field. |
    | `log_source` | string, null | None | shared | Process only inputs of the same log source. |
<!-- End arguments -->
