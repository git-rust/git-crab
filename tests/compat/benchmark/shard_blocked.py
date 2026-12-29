"""Fixed R02 offline child. Read one job from stdin, emit blocked slots only."""
import json
import sys


def blocked(request):
    job = request["job"]
    records = []
    for leg in job["legs"]:
        for attempt in range(1, job["attempts"]+1):
            for step in job["steps"]:
                for side in ("reference", "candidate"):
                    event = dict(case_id=job["case_id"], run_id=request["run_id"], state="blocked",
                                 leg=leg, side=side, attempt=attempt, step=step)
                    observation = dict(stage="offline_rehearsal", owner_sha256=request["owner_sha256"])
                    records.append(dict(event=event, observation=observation))
    batch = dict(version=1, driver=job["driver"], run_sha256=request["run_sha256"], records=records)
    return dict(case_id=job["case_id"], schedule_sha256=request["schedule_sha256"], batch=batch)


if __name__ == "__main__":
    json.dump(blocked(json.load(sys.stdin)), sys.stdout, sort_keys=True, separators=(",", ":"), allow_nan=False)
    sys.stdout.write("\n")
