# --8<-- [start:example]
import yaml
from detectmatelibrary import schemas
from detectmatelibrary.detectors.event_correlation_detector import EventCorrelationDetector

with open("docs/examples/detectors/event_correlation.yaml") as f:
    config = yaml.safe_load(f)
detector = EventCorrelationDetector(name="EventCorrelationDetector", config=config)

START = 1_700_000_000  # log time in seconds, as the parser's Time header variable carries it
LOGIN, SESSION = 1, 2  # event IDs of "user <*> logged in" and "session opened for <*>"


def log(event_id: int, seconds: int) -> schemas.ParserSchema:
    """A parsed login or session log, `seconds` after START."""
    return schemas.ParserSchema({"eventID": event_id, "headerVariables": {"Time": str(START + seconds)}})


# the first 40 logs train the detector (data_use_training: 40):
# a login every minute, its session a second later
for minute in range(20):
    detector.process(log(LOGIN, 60 * minute))
    detector.process(log(SESSION, 60 * minute + 1))

for minute in range(20, 25):  # five logins without a session
    alert = detector.process(log(LOGIN, 60 * minute))
# A miss shows on the next log. The rule allows 3 misses in its last 10 checks,
# so the fifth login, which shows the fourth miss, raises the alert.
print(dict(alert["alertDetails"]))
# {'EventID 1 -> EventID 2':
#     'EventID 2 is missing, but should follow EventID 1 (expected 7/10, observed 6/10)'}
# --8<-- [end:example]
