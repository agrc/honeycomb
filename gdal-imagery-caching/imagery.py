"""Build, deploy and run the Cloud Run imagery-cache job.

`run` executes four stages in order, polling each execution once a minute and
printing progress with an ETA: plan (1 task) -> render (1 task per z14 chunk,
max 10000) -> reduce (1 task per z8 parent) -> top (1 task). Rerunning the same
command resumes: the plan is reused and tasks with done markers skip their work.
"""

import argparse
import datetime
import heapq
import json
import re
import shlex
import subprocess
import sys
import time

DEFAULT_PROJECT = "ut-dts-agrc-honeycomb-prod"
DEFAULT_REGION = "us-central1"
DEFAULT_JOB = "imagery-cache"
DEFAULT_REPOSITORY = "gdal-imagery-cache"
DEFAULT_RESOURCES = {
    "cpu": 1,
    "memory_gib": 2,
    "retries": 3,
    "timeout_seconds": 7200,
    "parallelism": 250,
}
MEMORY_RANGE = {1: (1, 4), 2: (1, 8), 4: (2, 16), 8: (4, 32)}
POLL_SECONDS = 60


def _pattern(regex, message):
    def check(value):
        if not re.fullmatch(regex, value):
            raise argparse.ArgumentTypeError(message)
        return value

    return check


project = _pattern(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", "invalid Google Cloud project ID")
region = _pattern(r"[a-z]+(?:-[a-z]+)+[0-9]+", "invalid Cloud Run region")
job_name = _pattern(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", "invalid Cloud Run job name")
run_id = _pattern(
    r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?",
    "use 1-64 lowercase letters, digits and hyphens",
)
image_tag = _pattern(
    r"[a-z0-9][a-z0-9-]*-docker\.pkg\.dev/[a-z0-9][a-z0-9-]*/"
    r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9_][A-Za-z0-9_.-]*",
    "expected an Artifact Registry image reference with a tag",
)
digest_ref = re.compile(r"[a-z0-9][a-z0-9._/-]*@sha256:[a-f0-9]{64}")


def gcs_prefix(value):
    match = re.fullmatch(r"gs://([a-z0-9][a-z0-9._-]{1,220}[a-z0-9])/([A-Za-z0-9._/-]+)", value.rstrip("/"))
    if not match or any(part in ("", ".", "..") for part in match[2].split("/")):
        raise argparse.ArgumentTypeError("expected gs://BUCKET/PATH without empty, . or .. segments")
    return match[0]


def default_tag(args):
    return f"{args.region}-docker.pkg.dev/{args.project}/{DEFAULT_REPOSITORY}/worker:latest"


def call(command, dry_run, *, capture=False, quiet=False):
    if dry_run:
        print("DRY RUN:", shlex.join(command))
        return ""
    if not quiet:
        print("+", shlex.join(command), flush=True)
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=capture)
    except FileNotFoundError as error:
        raise RuntimeError(f"{command[0]} is not installed or not on PATH") from error
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip()
        raise RuntimeError(f"Command failed: {shlex.join(command)}\n{detail}".rstrip()) from error
    return result.stdout if capture else ""


def build(args):
    tag = args.image_tag or default_tag(args)
    call(["docker", "build", "--platform", "linux/amd64", "-t", tag, "."], args.dry_run)
    if args.push:
        call(["docker", "push", tag], args.dry_run)


def resolve_digest(args):
    tag = args.image_tag or default_tag(args)
    if args.dry_run:
        print(f"DRY RUN: {tag} would be resolved to an immutable digest.")
        return tag
    output = call([
        "gcloud", "artifacts", "docker", "images", "describe", tag,
        "--format=value(image_summary.fully_qualified_digest)",
    ], False, capture=True).strip()
    if not digest_ref.fullmatch(output) or output.split("@")[0] != tag.rsplit(":", 1)[0]:
        raise RuntimeError(f"Registry did not return a digest for {tag}")
    return output


def check_resources(args):
    low, high = MEMORY_RANGE[args.cpu]
    if not low <= args.memory_gib <= high:
        raise ValueError(f"--memory-gib must be {low}-{high} for {args.cpu} vCPU")
    for name, low, high in (
        ("retries", 0, 10), ("timeout_seconds", 1, 86400), ("parallelism", 1, 1000),
    ):
        if not low <= getattr(args, name) <= high:
            raise ValueError(f"--{name.replace('_', '-')} must be between {low} and {high}")


def deploy_command(args, image):
    service_account = args.service_account or f"compute-sa@{args.project}.iam.gserviceaccount.com"
    return [
        "gcloud", "run", "jobs", "deploy", args.job,
        f"--project={args.project}", f"--region={args.region}",
        f"--image={image}", f"--service-account={service_account}",
        "--tasks=1", f"--parallelism={args.parallelism}",
        f"--max-retries={args.retries}", f"--task-timeout={args.timeout_seconds}s",
        f"--cpu={args.cpu}", f"--memory={args.memory_gib}Gi",
        "--args=--help", "--quiet",
    ]


def deploy(args):
    check_resources(args)
    call(deploy_command(args, resolve_digest(args)), args.dry_run)
    if not args.dry_run:
        print("Job deployed; no execution started.")


def run_paths(args):
    source_bucket = args.source[5:].split("/", 1)[0]
    staging = f"gs://{source_bucket}/gdal-staging/{args.run_id}"
    destination = args.destination
    paths = (args.source, destination, staging)
    for i, left in enumerate(paths):
        for right in paths[i + 1:]:
            if left == right or left.startswith(right + "/") or right.startswith(left + "/"):
                raise ValueError("Source, destination and staging prefixes must not overlap")
    return staging, destination


def stage_args(args, stage, extra=()):
    values = [stage, f"--staging={args.staging}", *extra]
    if any("," in value for value in values):
        raise ValueError("Stage arguments must not contain commas")
    return values


def execute_command(args, stage, tasks, extra=()):
    """Start an execution; gcloud returns once it is running, without --wait."""
    return [
        "gcloud", "run", "jobs", "execute", args.job,
        f"--project={args.project}", f"--region={args.region}",
        f"--tasks={tasks}", f"--args={','.join(stage_args(args, stage, extra))}",
    ]


# --- progress and ETA ---------------------------------------------------------


def gcloud_json(args, *command):
    return json.loads(call(
        ["gcloud", "run", "jobs", *command, f"--project={args.project}",
         f"--region={args.region}", "--format=json"],
        False, capture=True, quiet=True,
    ) or "null")


def parse_time(value):
    # Cloud Run reports up to nanosecond precision; Python accepts microseconds.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    return datetime.datetime.fromisoformat(value)


def execution_args(execution):
    return execution["spec"]["template"]["spec"]["containers"][0].get("args", [])


def run_executions(args):
    """This run's executions of the job, newest first."""
    suffix = f"/gdal-staging/{args.run_id}"
    executions = gcloud_json(args, "executions", "list", f"--job={args.job}", "--limit=100") or []
    mine = [
        e for e in executions
        if any(a.startswith("--staging=") and a.endswith(suffix) for a in execution_args(e))
    ]
    return sorted(mine, key=lambda e: e["metadata"]["creationTimestamp"], reverse=True)


def estimate(tasks, total, parallelism, now):
    """Return (average finished-task seconds, remaining seconds), or (None, None) before any task finishes.

    tasks: (state, start, end) per task, using Cloud Run's runningState labels.
    Short tasks finish first, so finished durations alone underestimate. A running
    task is expected to take as long as finished tasks that outlasted it, or twice its
    elapsed time if none did. Pending tasks take the mean of finished and expected
    running durations, and start in parallelism slots as running tasks free them.
    """
    finished = [(end - start).total_seconds() for state, start, end in tasks if state == "Succeeded"]
    if not finished:
        return None, None
    elapsed = [(now - start).total_seconds() for state, start, _ in tasks if state == "Running" and start]
    left = []
    for seconds in elapsed:
        longer = [f - seconds for f in finished if f > seconds]
        left.append(sum(longer) / len(longer) if longer else seconds)
    expected = (sum(finished) + sum(elapsed) + sum(left)) / (len(finished) + len(elapsed))
    pending = max(total - len(finished) - len(elapsed) - sum(
        state in ("Failed", "Cancelled") for state, _, _ in tasks
    ), 0)
    slots = left + [0.0] * max(parallelism - len(left), 0)
    heapq.heapify(slots)
    for _ in range(pending):
        heapq.heappush(slots, heapq.heappop(slots) + expected)
    return sum(finished) / len(finished), max(slots, default=0.0)


def duration(seconds):
    seconds = int(round(seconds))
    units = [("d", 86400), ("h", 3600), ("m", 60), ("s", 1)]
    parts = []
    for name, size in units:
        if seconds >= size or (name == "s" and not parts):
            parts.append(f"{seconds // size}{name}")
            seconds %= size
        if len(parts) == 2 or (parts and name in ("h", "d") and not seconds):
            break
    return " ".join(parts) if parts[0][-1] in "dh" else "".join(parts)


def progress(execution, tasks, now):
    """One-line progress summary for an execution and its task list."""
    spec, status = execution["spec"], execution.get("status", {})
    total = spec.get("taskCount", 1)
    done = status.get("succeededCount", 0)
    line = (
        f"{execution_args(execution)[0]}: {done}/{total} done, "
        f"{status.get('runningCount', 0)} running, {status.get('failedCount', 0)} failed"
    )
    rows = [
        (
            task["metadata"].get("labels", {}).get("run.googleapis.com/runningState"),
            parse_time(task["status"]["startTime"]) if task["status"].get("startTime") else None,
            parse_time(task["status"]["completionTime"]) if task["status"].get("completionTime") else None,
        )
        for task in tasks
    ]
    average, remaining = estimate(rows, total, spec.get("parallelism") or total, now)
    if average is None:
        return line + " | ETA: calculating"
    line += f" | avg {duration(average)}/task"
    if status.get("completionTime"):
        return line + " | finished"
    finish = (now + datetime.timedelta(seconds=remaining)).astimezone()
    return line + f" | stage ETA ~{duration(remaining)} (≈ {finish:%Y-%m-%d %H:%M})"


def outcome(execution):
    """True when succeeded, False when failed or cancelled, None while running."""
    if not execution.get("status", {}).get("completionTime"):
        return None
    conditions = execution["status"].get("conditions", [])
    return any(c.get("type") == "Completed" and c.get("status") == "True" for c in conditions)


def report(args, name):
    execution = gcloud_json(args, "executions", "describe", name)
    tasks = gcloud_json(args, "executions", "tasks", "list", f"--execution={name}") or []
    print(progress(execution, tasks, datetime.datetime.now(datetime.timezone.utc)), flush=True)
    return execution


def wait_for(args, name):
    while True:
        execution = report(args, name)
        result = outcome(execution)
        if result:
            return execution
        if result is False:
            message = next(
                (c.get("message", "") for c in execution["status"].get("conditions", [])
                 if c.get("type") == "Completed"), "",
            )
            raise RuntimeError(f"Execution {name} failed: {message} Logs: {execution['status'].get('logUri', '')}")
        time.sleep(POLL_SECONDS)


def launch(args, stage, tasks, extra=()):
    """Start a stage, find its execution and poll it until it finishes."""
    started = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=2)
    call(execute_command(args, stage, tasks, extra), args.dry_run)
    if args.dry_run:
        return
    expected = stage_args(args, stage, extra)
    for _ in range(12):
        for execution in run_executions(args):
            if (
                execution_args(execution) == expected
                and parse_time(execution["metadata"]["creationTimestamp"]) >= started
            ):
                print(f"Execution {execution['metadata']['name']} started.", flush=True)
                return wait_for(args, execution["metadata"]["name"])
        time.sleep(5)
    raise RuntimeError(f"Started {stage} but could not find its execution; check the Cloud Run console")


# --- stage descriptions and summaries -------------------------------------------


def done_markers(args, stage):
    """Parse every done marker of a stage; gcloud concatenates them without separators."""
    text = call(
        ["gcloud", "storage", "cat", f"{args.staging}/done/{stage}/*.json"],
        False, capture=True, quiet=True,
    )
    decoder, markers, index = json.JSONDecoder(), [], 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        marker, index = decoder.raw_decode(text, index)
        markers.append(marker)
    return markers


def tile_counts(markers):
    counts = {}
    for marker in markers:
        for zoom, count in marker.get("tiles", {}).items():
            counts[int(zoom)] = counts.get(int(zoom), 0) + count
    return counts


def zoom_range(counts):
    return f"z{min(counts)}" if min(counts) == max(counts) else f"z{min(counts)}–{max(counts)}"


def elapsed(execution):
    status = execution.get("status", {})
    if not (status.get("startTime") and status.get("completionTime")):
        return "?"
    return duration((parse_time(status["completionTime"]) - parse_time(status["startTime"])).total_seconds())


def stage_summary(args, stage, execution):
    """Print wall time, tiles per zoom range and failures for a finished stage."""
    status = execution.get("status", {})
    retried, failed = status.get("retriedCount", 0), status.get("failedCount", 0)
    counts = tile_counts(done_markers(args, stage))
    tiles = f"{sum(counts.values()):,} tiles ({zoom_range(counts)})" if counts else "no tiles"
    print(
        f"  {stage} finished in {elapsed(execution)}: {tiles}; "
        f"{failed} failed, {retried} retried", flush=True,
    )
    return counts


def run(args):
    args.staging, destination = run_paths(args)
    template = f"{destination}/{{z}}/{{x}}/{{y}}"
    started = time.monotonic()
    print(f"Source: {args.source}\nTiles: {template}\nStaging: {args.staging}", flush=True)
    print(
        f"Stage 1/4 plan: listing {args.expected_source_count} source TIFFs and mapping their "
        f"footprints to zoom-14 chunks (1 task)…", flush=True,
    )
    execution = launch(args, "plan", 1, (
        f"--source={args.source}", f"--destination={destination}",
        f"--expected-source-count={args.expected_source_count}",
    ))
    if args.dry_run:
        summary = {"chunks": "<chunks>", "render_tasks": "<chunks>", "reduce_parents": ["<z8 parents>"]}
    else:
        summary = json.loads(call(
            ["gcloud", "storage", "cat", f"{args.staging}/plan.json"], False, capture=True
        ))
        if summary["config"]["destination"] != destination:
            raise ValueError("Staging plan targets a different destination; use a new --run-id")
        print(
            f"  plan finished in {elapsed(execution)}: {summary['sources']} sources cover "
            f"{summary['chunks']} chunks; source transparency {summary['source_validity']}",
            flush=True,
        )
    reduce_tasks = len(summary["reduce_parents"]) if not args.dry_run else "<z8 parents>"
    stages = (
        ("render", summary["render_tasks"],
         f"drawing zoom 20→14 tiles from the sources for {summary['chunks']} chunks"),
        ("reduce", reduce_tasks, "building zoom 13→8 tiles from the zoom-14 tiles"),
        ("top", 1, "building zoom 7→0 tiles from the zoom-8 tiles"),
    )
    totals = {}
    for number, (stage, tasks, description) in enumerate(stages, start=2):
        plural = "task" if tasks == 1 else "tasks"
        print(f"Stage {number}/4 {stage}: {description} ({tasks} {plural})…", flush=True)
        execution = launch(args, stage, tasks)
        if not args.dry_run:
            totals.update(stage_summary(args, stage, execution))
    if not args.dry_run:
        print(
            f"Done in {duration(time.monotonic() - started)}: {sum(totals.values()):,} tiles "
            f"written to {template}\n"
            f"If a run is interrupted, rerun the same command; finished tasks are skipped.",
            flush=True,
        )


def parser():
    root = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = root.add_subparsers(dest="command", required=True)
    build_parser = commands.add_parser("build", help="Build the worker image, optionally push it")
    deploy_parser = commands.add_parser("deploy", help="Create or update the job with the image digest")
    run_parser = commands.add_parser("run", help="Plan, render and reduce a cache, waiting for each stage")
    for sub in (build_parser, deploy_parser, run_parser):
        sub.add_argument("--project", type=project, default=DEFAULT_PROJECT)
        sub.add_argument("--region", type=region, default=DEFAULT_REGION)
        sub.add_argument("--dry-run", action="store_true", help="Print commands without running them")
    for sub in (build_parser, deploy_parser):
        sub.add_argument("--image-tag", type=image_tag, help="Override the registry image tag")
    for sub in (deploy_parser, run_parser):
        sub.add_argument("--job", type=job_name, default=DEFAULT_JOB)
    build_parser.add_argument("--push", action="store_true", help="Push the tag after building")
    deploy_parser.add_argument("--service-account", help="Default: compute-sa in the project")
    deploy_parser.add_argument("--cpu", type=int, choices=sorted(MEMORY_RANGE), default=DEFAULT_RESOURCES["cpu"])
    for name in ("memory_gib", "retries", "timeout_seconds", "parallelism"):
        deploy_parser.add_argument(f"--{name.replace('_', '-')}", type=int, default=DEFAULT_RESOURCES[name])
    run_parser.add_argument("--source", type=gcs_prefix, required=True, help="gs:// prefix of source TIFFs")
    run_parser.add_argument(
        "--destination", type=gcs_prefix, required=True,
        help="Tile root; tiles go to DESTINATION/z/x/y. Mind bucket visibility.",
    )
    run_parser.add_argument("--run-id", type=run_id, required=True, help="Unique ID for staging state")
    run_parser.add_argument("--expected-source-count", type=int, required=True)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        {"build": build, "deploy": deploy, "run": run}[args.command](args)
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
