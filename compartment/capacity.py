"""Persistent work admission limits shared by operator and scheduler paths."""

from .store import require


DEFAULTS = {
    "max_active_runs_per_account": 5,
    "max_active_runs_per_project": 10,
    "max_active_runs": 100,
    "max_runs_per_account": 100,
    "max_runs_per_project": 500,
    "max_runs": 5000,
    "max_schedules_per_account": 10,
    "max_schedules_per_project": 25,
    "max_schedules": 250,
    "max_pending_tasks_per_project": 100,
    "max_pending_tasks": 1000,
    "max_meetings_per_project": 1000,
    "max_meetings": 10000,
    "max_nodes": 100000,
    "schedule_batch_size": 5,
    "schedule_min_delay": 30,
}
OPEN_RUN_STATES = {"active", "paused", "awaiting acceptance"}
PENDING_TASK_STATES = {"queued", "running", "waiting", "blocked", "pending approval"}
RUN_NODE_RESERVE = 100
TASK_NODE_RESERVE = 10


def limits(tx):
    return {**DEFAULTS, **tx.get("policy")["body"]}


def _creator(node):
    return node["body"].get("created_by", node["origin"])


def storage_room(tx, reserve):
    total = tx.sql("SELECT COUNT(*) AS total FROM nodes").fetchone()["total"]
    return total + reserve <= limits(tx)["max_nodes"]


def task_room(tx, project):
    policy = limits(tx)
    pending = [
        task
        for task in tx.all("task")
        if task["body"]["state"] in PENDING_TASK_STATES
    ]
    if (
        not storage_room(tx, TASK_NODE_RESERVE)
        or len(pending) >= policy["max_pending_tasks"]
    ):
        return False
    runs = {run["id"]: run["body"] for run in tx.all("run")}
    return (
        sum(runs[task["run"]]["operator"] == project for task in pending)
        < policy["max_pending_tasks_per_project"]
    )


def require_task_room(tx, project):
    require(task_room(tx, project), "Work queue capacity reached", 429)


def run_room(tx, project, creator, count_history=True):
    policy = limits(tx)
    runs = tx.all("run")
    active = [
        run
        for run in runs
        if run["body"]["status"] in OPEN_RUN_STATES
    ]
    operations = [run for run in runs if "chat_owner" not in run["body"]]
    history_room = (
        not count_history
        or (
            len(operations) < policy["max_runs"]
            and sum(run["body"]["operator"] == project for run in operations)
            < policy["max_runs_per_project"]
            and sum(
                run["body"]["operator"] == project and _creator(run) == creator
                for run in operations
            )
            < policy["max_runs_per_account"]
        )
    )
    return (
        history_room
        and storage_room(tx, RUN_NODE_RESERVE)
        and task_room(tx, project)
        and len(active) < policy["max_active_runs"]
        and sum(run["body"]["operator"] == project for run in active)
        < policy["max_active_runs_per_project"]
        and sum(
            run["body"]["operator"] == project and _creator(run) == creator
            for run in active
        )
        < policy["max_active_runs_per_account"]
    )


def require_run_room(tx, project, creator, count_history=True):
    require(
        run_room(tx, project, creator, count_history), "Run capacity reached", 429
    )


def meeting_room(tx, project):
    policy = limits(tx)
    meetings = tx.all("meeting")
    runs = {run["id"]: run["body"] for run in tx.all("run")}
    return (
        task_room(tx, project)
        and len(meetings) < policy["max_meetings"]
        and sum(runs[meeting["run"]]["operator"] == project for meeting in meetings)
        < policy["max_meetings_per_project"]
    )


def require_meeting_room(tx, project):
    require(meeting_room(tx, project), "Meeting capacity reached", 429)


def require_schedule_room(tx, project, creator):
    policy = limits(tx)
    require(storage_room(tx, 1), "Storage capacity reached", 429)
    total = tx.sql(
        "SELECT COUNT(*) AS total FROM nodes WHERE kind=?", ("schedule",)
    ).fetchone()["total"]
    require(total < policy["max_schedules"], "Schedule quota reached", 429)
    schedules = tx.all("schedule")
    require(
        sum(schedule["body"]["project"] == project for schedule in schedules)
        < policy["max_schedules_per_project"],
        "Schedule quota reached",
        429,
    )
    require(
        sum(
            schedule["body"]["project"] == project
            and schedule["origin"] == creator
            for schedule in schedules
        )
        < policy["max_schedules_per_account"],
        "Schedule quota reached",
        429,
    )
