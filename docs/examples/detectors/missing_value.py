# --8<-- [start:example]
import yaml
from detectmatelibrary import schemas
from detectmatelibrary.detectors.missing_value_detector import MissingValueDetector

with open("docs/examples/detectors/missing_value.yaml") as f:
    config = yaml.safe_load(f)
detector = MissingValueDetector(name="SilentHostDetector", config=config)

START = 1_700_000_000  # log time in seconds, as the parser's Time header variable carries it


def backup(host: str, seconds: int) -> schemas.ParserSchema:
    """What a parser emits for '<time> backup finished on <host>'."""
    return schemas.ParserSchema(
        {"eventID": 0, "variables": [host], "headerVariables": {"Time": str(START + seconds)}}
    )


# the first 4 logs train the detector (data_use_training: 4): both hosts report every minute
for log in [backup("db-1", 0), backup("web-1", 10), backup("db-1", 60), backup("web-1", 70)]:
    detector.process(log)

print(detector.process(backup("db-1", 120)))  # None: web-1 was seen 50 s ago
alert = detector.process(backup("db-1", 180))  # web-1 has been silent for 110 s
print(dict(alert["alertDetails"]))  # {'EventID 0 - host': "Missing value: 'web-1' overdue 20s (interval 90)"}
# --8<-- [end:example]
