# Event Correlation Detector [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/detectors/event_correlation_detector.py)]

The Event Correlation Detector learns which events belong together in time, as rules like "event B follows event A within a few seconds" or "event B precedes event A", and raises alerts when a rule stops holding. It is useful to notice broken workflows, for example a login without its session or a job start without its end. It is a port of the AMiner EventCorrelationDetector.

## In/out

Input and output schemas in the pipeline

|            | Schema                     | Description        |
|------------|----------------------------|--------------------|
| **Input**  | [ParserSchema](../schemas.md) | Structured log  |
| **Output** | [DetectorSchema](../schemas.md) | Alert / finding |

## At a glance

| Learns from training data | Auto-configuration | Needs `events` | Federation |
|---|---|---|---|
| ✅ | ❌ | ❌ (optional, adds variable values to the event) | ✅ (rules only) |

## Description

During training, a log is paired with the recent logs kept as candidates into random hypotheses: "B follows A" (forward) or "B precedes A" (backward), within `hypothesis_max_delta_time` seconds. A hypothesis is observed every time A occurs. It becomes a rule once B was there in `min_eval_true` of at most `max_observations` observations, and it is dropped as soon as that can no longer happen. `min_eval_true` comes from a binomial test with `p0` and `alpha`.

This needs a lot of training data. With the defaults (`max_observations` 500, `p0` 0.9, `alpha` 0.05), a pair has to hold 439 times before it becomes a rule, so an event that occurs once a minute needs more than seven hours of training logs. A smaller `max_observations` learns faster (50: 41 times) but tests each pair on fewer observations.

Every log that takes part checks every rule. A forward rule waits up to `hypothesis_max_delta_time` seconds after A for B; a backward rule looks back that far when A comes. Each rule keeps its last `max_observations` checks and alerts when they hold more misses than training allows; after an alert, its window starts again. With the defaults, a single missing event does not alert: every rule allows at least the misses the binomial test allows (61 of 500), and one whose hit rate in training was below `p0` allows more. With `process()`, the logs used for training are checked as well; a rule learned from a log is checked from the next log on.

Time is the log time from the parser's `Time` header variable, in whole seconds, not the clock: a missing B is noticed on the first log after its window, so nothing is reported while no log arrives. Logs without a readable `Time` are skipped.

The hypotheses are random: `seed` makes runs reproducible, as the same seed and the same logs give the same rules.

Without `events`, the event of a log is its event ID. With `events`, only the configured event IDs take part, and the event is the event ID together with the values of its configured variables, so rules are learned per value (for example per user); a variable missing from a log is left out.

Only the rules are saved (`persist`, `export_state`) and federated; when two detectors learned the same rule with different thresholds, federation keeps the more tolerant one. After a restart the rules stay; hypotheses, pending checks and the rule windows start empty, as in the AMiner.

## Example

```python title="Example"
--8<-- "docs/examples/detectors/event_correlation.py:example"
```

## Configuration file

The configuration used by the example above. It sets only what this use case needs; every other parameter keeps its default (see [Configuration arguments](#configuration-arguments)).

```yaml title="Configuration"
--8<-- "docs/examples/detectors/event_correlation.yaml"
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
    | `method_type` | string | event_correlation_detector | shared | Indicates what type of method it is. |
    | `auto_config` | boolean | True | shared | Runs the configuration step before the training process. Has no effect unless data_use_configure is set. |
    | `events` | object | {} | shared | Events configuration dict keyed by event_id. |
    | `global` | object | {} | shared | Instances monitoring event-independent header variables (e.g. hostname, level), keyed by instance name. Written as `global` in YAML. |
    | `persist` | object, null | None | shared | Periodic state saving (path, interval_seconds, events_until_save, auto_load, storage_options). None disables it. See Saving state (persist) on the Detectors page. |

???+ note "params"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `hypothesis_max_delta_time` | number | 5.0 | specific | Seconds of log time within which the second event of a pair must follow (or precede) the first. |
    | `max_hypotheses` | integer | 1000 | specific | No new hypotheses are made while this many are open; checked once per log, so one log can add up to candidates_size more. |
    | `generation_probability` | number | 1.0 | specific | Probability that a log is kept as a candidate to pair later logs with. |
    | `generation_factor` | number | 1.0 | specific | Probability that a log is paired with all current candidates into new hypotheses. |
    | `candidates_size` | integer | 10 | specific | Candidates kept at most. |
    | `max_observations` | integer | 500 | specific | Observations a hypothesis is tested on before it becomes a rule or is dropped, and the number of recent checks a rule is judged on. At most 1000; larger values can overflow the binomial test. |
    | `p0` | number | 0.9 | specific | Share of observations in which a pair must hold to become a rule (binomial test). |
    | `alpha` | number | 0.05 | specific | Significance level of the binomial test. |
    | `hypotheses_eval_delta_time` | number | 120.0 | specific | Seconds of log time between the rounds that drop hypotheses no longer observed. |
    | `delta_time_to_discard_hypothesis` | number | 180.0 | specific | Seconds of log time without observations after which a hypothesis is dropped. Must be >= hypotheses_eval_delta_time. |
    | `seed` | integer | 0 | specific | Seed for the random hypothesis generation; the same seed and input give the same rules. |
    | `start_id` | integer | 10 | shared | Number used to start the unique ID generator. |
    | `data_use_training` | integer, null | None | shared | Number of logs used for training. None skips training. |
    | `data_use_configure` | integer, null | None | shared | Number of logs used for the configuration step. None skips it. |
    | `use_config_data_as_training` | boolean | True | shared | Reuse configuration records as training data. |
    | `train_buffer_max_records` | integer | 100000 | shared | Configure records kept in memory for training (use_config_data_as_training) before the buffer spills to Parquet files on disk, in parts of this many records. |
    | `train_buffer_dir` | string, null | None | shared | Local directory for the spilled training buffer. None uses the system temp directory (TMPDIR). Each spill goes to a private detectmate-train-* directory, removed after training reads it; a killed process leaves it behind. |
    | `connector_name` | string, null | None | shared | Add a connector to the output schema. |
    | `connector_url` | string, null | None | shared | Set up the URL of the connector for the output schema. |
    | `parser` | string, null | None | shared | Name of the parser used. |
<!-- End arguments -->
