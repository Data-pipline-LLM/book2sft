"""Pure downstream child retry decision, independent of Temporal and DB."""


def child_submission_state(stage, row, snapshot):
    child = (snapshot.get("job") or {}).get("downstream_job_id")
    # Manual retry invalidates a failed stage to pending and increases the
    # parent attempt. Do not poll the old terminal child forever.
    if row and row["status"] == "pending":
        return None, child if stage == "chunker" else None
    return child, None
