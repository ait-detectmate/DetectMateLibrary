from detectmatelibrary.schemas import DetectorSchema


def make_alert(
    alert_id: str, timestamp: int, description: str = "login"
) -> DetectorSchema:
    return DetectorSchema(
        {
            "detectorID": "detector",
            "detectorType": "dummy",
            "alertID": alert_id,
            "detectedTimestamp": timestamp,
            "logIDs": [f"log-{alert_id}"],
            "score": 0.0,
            "logTimestamps": [timestamp],
            "description": description,
            "receivedTimestamp": timestamp,
            "alertDetails": {"severity": "low"},
        }
    )
