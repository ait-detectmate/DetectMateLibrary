# Event Correlation Detector [[Code](https://github.com/ait-detectmate/DetectMateLibrary/blob/main/src/detectmatelibrary/detectors/event_correlation_detector.py)]

The Event Correlation Detector learns which events belong together in time, as rules like "event B follows event A within a few seconds" or "event B precedes event A", and raises alerts when a rule stops holding. It notices broken workflows, such as a login without its session or a job start without its end.

## In/out

Input and output schemas in the pipeline

|            | Schema                     | Description        |
|------------|----------------------------|--------------------|
| **Input**  | [ParserSchema](../schemas.md) | Structured log  |
| **Output** | [DetectorSchema](../schemas.md) | Alert / finding |

## At a glance

| Learns from training data | Auto-configuration | Needs `events` | Federation |
|---|---|---|---|
| ✅ | ✅ picks the time windows and `max_observations` | ❌ (optional, adds variable values to the event) | ✅ (rules only) |

## Description

During training, a log is paired with the recent logs kept as candidates into random hypotheses: "B follows A" (forward) or "B precedes A" (backward), within `max_dtime` seconds. A hypothesis is observed every time A occurs. It becomes a rule once B was there in `min_eval_true` of at most `max_observations` observations, and dropped as soon as that can no longer happen. `min_eval_true` comes from a binomial test with `p0` and `alpha`. The same `seed` and logs give the same rules.

Every log that takes part checks every rule. A forward rule waits up to `max_dtime` seconds after A for B; a backward rule looks back that far when A comes. Each rule keeps its last `max_observations` checks and alerts when they hold more misses than training allows; after an alert, its window starts again. With `process()`, training logs are checked too, from the log after the one a rule was learned from.

Time is the log time of the parser's `Time` header variable in whole seconds, not the clock: a missing B shows on the first log after its window. Logs without a readable `Time` are skipped.

Without `events`, the event of a log is its event ID. With `events`, only the configured event IDs take part. The event is then the event ID with the values of its configured variables, so rules are learned per value, for example per user.

Only the rules are saved (`persist`, `export_state`) and federated, each with the `max_dtime` it was learned with. After a restore or a federation, the detector uses the longest of these windows if it is longer than its own; a rule learned twice keeps the more tolerant threshold. Hypotheses and pending checks start empty.

### Auto configuration

With `auto_config: True` and a configure phase (`data_use_configure`), the detector sets the parameters left at `null` from its logs; a parameter it cannot measure keeps its default, with a warning. `max_dtime` holds 99.9 % of the delays between events that belong together, at most `auto_config_params.max_dtime_limit`. `max_observations` is the largest value up to 500 whose `min_eval_true` a typical event reaches within half the training, at least 10. `dtime_discard` is twice the longest pause of a frequent event, at least `eval_dtime`.

Without a configure phase, `null` means 5 s, 500 and 180 s, and a pair has to hold 439 times to become a rule. `p0`, `alpha` and `events` stay your choice.

```yaml title="Configuration"
detectors:
  LoginSessionDetector:
    method_type: event_correlation_detector
    auto_config: true
    params:
      data_use_configure: 2000   # logs to pick the parameters from; they are trained on as well
      p0: 1.0                    # report a single missing event
```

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
    | `max_dtime` | number, null | None | specific | Seconds of log time within which the second event of a pair must follow (or precede) the first. None: the configure phase picks it; without one, 5. |
    | `max_hypotheses` | integer | 1000 | specific | No new hypotheses are made while this many are open; checked once per log, so one log can add up to candidates_size more. |
    | `generation_prob` | number | 1.0 | specific | Probability that a log is kept as a candidate to pair later logs with. |
    | `generation_factor` | number | 1.0 | specific | Probability that a log is paired with all current candidates into new hypotheses. |
    | `candidates_size` | integer | 10 | specific | Candidates kept at most. |
    | `max_observations` | integer, null | None | specific | Observations a hypothesis is tested on before it becomes a rule or is dropped, and the number of recent checks a rule is judged on. At least 2 and at most 1000; larger values can overflow the binomial test. None: the configure phase picks it; without one, 500. |
    | `p0` | number | 0.9 | specific | Share of observations in which a pair must hold to become a rule (binomial test). |
    | `alpha` | number | 0.05 | specific | Significance level of the binomial test. |
    | `eval_dtime` | number | 120.0 | specific | Seconds of log time between the rounds that drop hypotheses no longer observed. |
    | `dtime_discard` | number, null | None | specific | Seconds of log time without observations after which a hypothesis is dropped. Must be >= eval_dtime. None: the configure phase picks it; without one, 180, or eval_dtime if that is longer. |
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

??? note "auto_config_params (read only while auto_config is true)"

    | Field | Type | Default | Scope | Description |
    |---|---|---|---|---|
    | `max_dtime_limit` | number | 60.0 | specific | Longest max_dtime the configure phase picks, in seconds of log time. |
<!-- End arguments -->
