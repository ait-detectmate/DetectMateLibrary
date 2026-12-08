# Missing Value Detector [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/detectors/missing_value_detector.py)]

The Missing Value Detector raises alerts when a value seen in training stops appearing in configured fields (for example a host, service, or user that no longer shows up in the logs). It is useful to notice stopped services, disabled logging, or hosts that went silent.

## In/out

Input and output schemas in the pipeline

|            | Schema                     | Description        |
|------------|----------------------------|--------------------|
| **Input**  | [ParserSchema](../schemas.md) | Structured log  |
| **Output** | [DetectorSchema](../schemas.md) | Alert / finding |

## At a glance

| Learns from training data | Auto-configuration | Needs `events` | Federation |
|---|---|---|---|
| ✅ | ✅ picks the variables whose values keep coming back | ✅ unless `auto_config: true` | ✅ (learned values only) |

## Description

For each monitored field, this detector keeps the values observed during training and the log time each value was last seen. Every log checks every learned value: a value not seen for more than `default_interval` seconds is reported, together with how long it is overdue. A reported value then stays quiet for `realert_interval` seconds, even if it comes back in between, and is reported again if it is overdue then. Values that first appear after training are not added. A value that comes back after a long gap is reported on the log that brings it back. With `process()`, the logs used for training are checked as well, so a value that already goes missing during training is reported then.

With `combine_values: true` (the default), the variables of an instance are tracked together, as one tuple of values, as in the [New Value Combo Detector](combo.md), and each `global` instance is a tuple of its own: the tuple counts as seen only on a log that has all of them. With `false`, each variable is tracked on its own, as in the [New Value Detector](new_value.md).

Time is the log time from the parser's `Time` header variable, in whole seconds, not the clock, so nothing is reported while no log arrives. Logs without a readable `Time` are skipped. The last-seen and realert times are part of the saved state (`persist`, `export_state`), so after a restart the first log is checked against the times saved before. Federation shares the learned values, not these times: a detector rebuilt from a federated state checks a value only once it has seen it.

### Auto configuration

With `auto_config: true`, the configure phase uses the detector's own check as its change signal. Each value is present or missing, as in detection: missing once it has not been seen for more than `default_interval` seconds of log time. A log where a value of a variable first appears, goes missing or comes back counts as a change, and the variables whose changes die down are monitored. So a variable whose values keep coming back within `default_interval`, with no new ones late in the phase, is picked, while one with a new value on every log is left out, and so is one whose values sometimes come back later than `default_interval`, since it keeps changing. A variable with a single value counts as `STATIC` however often it went missing, so it is picked only if that value always came back within `default_interval`. Each picked variable is monitored on its own, with `combine_values: true` as a tuple of one.

If the configure phase covers less than `default_interval` seconds of log time, no value can go missing in it, and only first appearances count, as in the [New Value Detector](new_value.md).

## Example

```python title="Example"
--8<-- "docs/examples/detectors/missing_value.py:example"
```

## Configuration file

The configuration used by the example above. It sets only what this use case needs; every other parameter keeps its default (see [Configuration arguments](#configuration-arguments)).

```yaml title="Configuration"
--8<-- "docs/examples/detectors/missing_value.yaml"
```

The same file works unchanged in both places a detector runs:

- **Library**: load it with `yaml.safe_load` and pass the dict as `config=`, as in the example. The key under `detectors:` must match the detector's `name`.
- **[DetectMateService](https://github.com/ait-detectmate/DetectMateService)**: use it as the service's detector configuration.

## Configuration arguments

All parameters this detector accepts, grouped by the YAML block they go in. **Scope** tells whether a parameter is `specific` to this detector or `shared` with other detectors (see the [Detectors overview](../detectors.md#common-parameters-all-detectors)). Where this detector changes a shared default, the shared value is shown in brackets.

<!-- Start arguments -->
??? note "Top level"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `method_type` | string | missing_value_detector | shared | Indicates what type of method it is. |
    | `auto_config` | boolean | True | shared | Runs the configuration step before the training process. Has no effect unless data_use_configure is set. |
    | `events` | object | {} | shared | Events configuration dict keyed by event_id. |
    | `global` | object | {} | shared | Instances monitoring event-independent header variables (e.g. hostname, level), keyed by instance name. Written as `global` in YAML. |
    | `persist` | object, null | None | shared | Periodic state saving (path, interval_seconds, events_until_save, auto_load, storage_options). None disables it. See Saving state (persist) on the Detectors page. |

???+ note "params"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `default_interval` | integer | 3600 | specific | Seconds of log time a value learned in training may stay unseen before it is reported missing. |
    | `realert_interval` | integer | 36000 | specific | Seconds of log time after a report before a value that is still missing is reported again. Must be >= default_interval. |
    | `combine_values` | boolean | True | specific | Track the variables of an instance together, as one tuple of values. False tracks each variable on its own. |
    | `start_id` | integer | 10 | shared | Number used to start the unique ID generator. |
    | `data_use_training` | integer, null | None | shared | Number of logs used for training. None skips training. |
    | `data_use_configure` | integer, null | None | shared | Number of logs used for the configuration step. None skips it. |
    | `use_config_data_as_training` | boolean | True | shared | Reuse configuration records as training data. |
    | `train_buffer_max_records` | integer | 100000 | shared | Configure records kept in memory for training (use_config_data_as_training) before the buffer spills to Parquet files on disk, in parts of this many records. |
    | `train_buffer_dir` | string, null | None | shared | Local directory for the spilled training buffer. None uses the system temp directory (TMPDIR). Each spill goes to a private detectmate-train-* directory, removed after training reads it; a killed process leaves it behind. |
    | `connector_name` | string, null | None | shared | Add a connector to the output schema. |
    | `connector_url` | string, null | None | shared | Set up the URL of the connector for the output schema. |
    | `parser` | string, null | None | shared | Name of the parser used. |
    | `allow_fed` | boolean | False | shared | Builds the stores needed to take part in federation. |

??? note "auto_config_params (read only while auto_config is true)"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `classification.index` | boolean | True | shared | Segment-mean test over equal-count segments. |
    | `classification.time` | boolean | False | shared | Segment-mean test over equal-duration segments. Needs timestamp_variable. |
    | `classification.segment_thresholds` | array | [1.1, 0.3, 0.1, 0.01] | shared | Upper bound on the mean change rate, one per segment; the list length is the segment count. Used by index and time. |
    | `classification.slope_index` | boolean | False | shared | Change-centroid test on the index axis. |
    | `classification.slope_time` | boolean | False | shared | Change-centroid test on the time axis. Needs timestamp_variable. |
    | `classification.slope_threshold` | number | -0.05 | shared | A variable is STABLE when its change centroid (-0.5 to +0.5) is at or below this. Used by slope_index and slope_time. |
    | `classification.decision` | string | consensus | shared | How the enabled methods' verdicts combine: consensus needs all of them, majority needs more than half. |
    | `timestamp_variable` | string, null | None | shared | Header variable (from the parser's log_format) holding each event's time. Required by the time and slope_time classification methods. |
    | `timestamp_format` | string, null | None | shared | Format of timestamp_variable. None detects it automatically. |
    | `use_stable_vars` | boolean | True | shared | Monitor the variables the configure phase classifies as STABLE. |
    | `use_static_vars` | boolean | True | shared | Monitor the variables the configure phase classifies as STATIC (a single value). |
<!-- End arguments -->
