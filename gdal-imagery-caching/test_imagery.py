import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import imagery

RUN = [
    "run", "--source=gs://src-bucket/tiffs", "--destination=gs://out-bucket/WMTS",
    "--run-id=test-01", "--expected-source-count=16", "--job=imagery-cache-test",
]


UTC = imagery.datetime.timezone.utc
NOW = imagery.datetime.datetime(2026, 12, 23, 1, 0, tzinfo=UTC)


def at(minutes):
    return NOW + imagery.datetime.timedelta(minutes=minutes)


def iso(minutes):
    return at(minutes).strftime("%Y-%m-%dT%H:%M:%S.123456789Z")


class FakeGcloud:
    """Simulate execute/list/describe/tasks; each execution needs one running poll."""

    def __init__(self, plan, fail_stage=None):
        self.plan, self.fail_stage = plan, fail_stage
        self.executions, self.calls, self.polls = [], [], {}
        self.markers = {}

    def __call__(self, command, dry_run, capture=False, quiet=False):
        self.calls.append(command)
        if command[:3] == ["gcloud", "storage", "cat"]:
            if command[3].endswith("/plan.json"):
                return json.dumps(self.plan)
            stage = command[3].split("/done/")[1].split("/")[0]
            return "".join(json.dumps(m) for m in self.markers.get(stage, []))
        if command[3] == "execute":
            args = command[8].removeprefix("--args=").split(",")
            self.executions.append({
                "metadata": {"name": f"job-{len(self.executions)}", "creationTimestamp": iso(0)},
                "spec": {"taskCount": int(command[7].split("=")[1]), "parallelism": 50,
                         "template": {"spec": {"containers": [{"args": args}]}}},
                "status": {},
            })
            return ""
        if command[3:5] == ["executions", "list"]:
            return json.dumps(self.executions[::-1])
        name = command[5] if command[4] == "describe" else command[6].split("=")[1]
        execution = next(e for e in self.executions if e["metadata"]["name"] == name)
        if command[4] == "describe":
            self.polls[name] = self.polls.get(name, 0) + 1
            if self.polls[name] > 1:
                failed = execution["spec"]["template"]["spec"]["containers"][0]["args"][0] == self.fail_stage
                execution["status"] = {
                    "startTime": iso(0), "completionTime": iso(5), "retriedCount": 1,
                    "succeededCount": execution["spec"]["taskCount"],
                    "conditions": [{"type": "Completed", "status": "False" if failed else "True",
                                    "message": "Task failed."}],
                }
            return json.dumps(execution)
        return "[]"


class EstimateTest(unittest.TestCase):
    def test_calculating_until_a_task_finishes(self):
        self.assertEqual(imagery.estimate([("Running", at(0), None)], 10, 5, at(3)), (None, None))

    def test_eta_uses_average_running_progress_and_parallelism(self):
        tasks = [("Succeeded", at(0), at(10)), ("Succeeded", at(0), at(30))]
        tasks += [("Running", at(15), None)] * 2
        average, remaining = imagery.estimate(tasks, 10, 2, at(20))
        self.assertEqual(average, 20 * 60)
        # Two running tasks have 15 min left each and 6 pending need 20 min each, over 2 workers.
        self.assertEqual(remaining, (2 * 15 + 6 * 20) * 60 / 2)

    def test_effective_parallelism_is_capped_by_remaining_tasks(self):
        tasks = [("Succeeded", at(0), at(10))] * 8
        self.assertEqual(imagery.estimate(tasks, 10, 50, at(10))[1], 10 * 60)

    def test_early_short_tasks_do_not_collapse_the_eta(self):
        # salt-lake-96-01 render: 299 tasks, parallelism 250; sparse edge chunks finish
        # first while full chunks take ~3 min. The old estimate printed 9s, 3s and 5s.
        def snapshot(done, mean, running, now):
            spread = mean - 20
            tasks = [
                ("Succeeded", NOW, NOW + imagery.datetime.timedelta(seconds=20 + 2 * spread * i / (done - 1)))
                for i in range(done)
            ]
            tasks += [("Running", NOW, None)] * running
            average, left = imagery.estimate(tasks, 299, 250, NOW + imagery.datetime.timedelta(seconds=now))
            self.assertAlmostEqual(average, mean)
            return left

        for done, mean, running, now in ((27, 43, 223, 70), (37, 52, 246, 90), (60, 78, 223, 140)):
            self.assertGreater(snapshot(done, mean, running, now), 120)

    def test_progress_line(self):
        execution = {
            "spec": {"taskCount": 80, "parallelism": 50,
                     "template": {"spec": {"containers": [{"args": ["render"]}]}}},
            "status": {"succeededCount": 1, "runningCount": 50},
        }
        task = {"metadata": {"labels": {"run.googleapis.com/runningState": "Succeeded"}},
                "status": {"startTime": iso(0), "completionTime": iso(41)}}
        line = imagery.progress(execution, [task], at(41))
        self.assertTrue(line.startswith("render: 1/80 done, 50 running, 0 failed | avg 41m/task | stage ETA ~"))
        self.assertEqual(
            imagery.progress(execution, [], at(41)),
            "render: 1/80 done, 50 running, 0 failed | ETA: calculating",
        )

    def test_duration_format(self):
        self.assertEqual(
            [imagery.duration(s) for s in (12, 87, 2460, 3600, 98700)],
            ["12s", "1m27s", "41m", "1h", "1d 3h"],
        )


class ImageryCliTest(unittest.TestCase):
    def run_fake(self, fake, argv=RUN):
        with patch.object(imagery, "call", fake), patch.object(imagery.time, "sleep"), \
                patch.object(imagery, "datetime", wraps=imagery.datetime) as clock, \
                redirect_stdout(io.StringIO()) as out, patch("sys.stderr", io.StringIO()) as err:
            clock.datetime.now.return_value = NOW
            code = imagery.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_run_executes_four_stages_in_order_and_polls(self):
        plan = {
            "config": {"destination": "gs://out-bucket/WMTS"},
            "sources": 16, "chunks": 232, "render_tasks": 232,
            "reduce_parents": [[46, 97], [47, 97]], "source_validity": {"none": 16},
        }
        fake = FakeGcloud(plan)
        code, out, _ = self.run_fake(fake)
        self.assertEqual(code, 0)
        executes = [c for c in fake.calls if c[3] == "execute"]
        self.assertEqual([c[8].split(",")[0] for c in executes], [
            "--args=plan", "--args=render", "--args=reduce", "--args=top",
        ])
        self.assertEqual([c[7] for c in executes], ["--tasks=1", "--tasks=232", "--tasks=2", "--tasks=1"])
        self.assertFalse(any("--wait" in c for c in executes))
        self.assertTrue(executes[0][8].endswith(",--destination=gs://out-bucket/WMTS,--expected-source-count=16"))
        self.assertIn("--staging=gs://src-bucket/gdal-staging/test-01", executes[1][8])
        self.assertEqual(fake.polls, {f"job-{i}": 2 for i in range(4)})
        self.assertIn("render: 0/232 done, 0 running, 0 failed | ETA: calculating", out)

    def test_run_explains_stages_and_summarizes_tiles(self):
        plan = {"config": {"destination": "gs://out-bucket/WMTS"}, "sources": 16, "chunks": 80,
                "render_tasks": 80, "reduce_parents": [[1, 1], [1, 2]], "source_validity": {"nodata": 16}}
        fake = FakeGcloud(plan)
        fake.markers = {
            "render": [{"tiles": {"20": 100, "19": 25}}, {"tiles": {"20": 4, "14": 1}}],
            "reduce": [{"tiles": {"13": 2, "8": 1}}],
            "top": [{"tiles": {"0": 1}}],
        }
        code, out, _ = self.run_fake(fake)
        self.assertEqual(code, 0)
        for line in (
            "Stage 1/4 plan: listing 16 source TIFFs and mapping their footprints to zoom-14 chunks (1 task)…",
            "  plan finished in 5m: 16 sources cover 80 chunks; source transparency {'nodata': 16}",
            "Stage 2/4 render: drawing zoom 20→14 tiles from the sources for 80 chunks (80 tasks)…",
            "  render finished in 5m: 130 tiles (z14–20); 0 failed, 1 retried",
            "Stage 3/4 reduce: building zoom 13→8 tiles from the zoom-14 tiles (2 tasks)…",
            "  reduce finished in 5m: 3 tiles (z8–13); 0 failed, 1 retried",
            "Stage 4/4 top: building zoom 7→0 tiles from the zoom-8 tiles (1 task)…",
            "  top finished in 5m: 1 tiles (z0); 0 failed, 1 retried",
            "If a run is interrupted, rerun the same command; finished tasks are skipped.",
        ):
            self.assertIn(line + "\n", out)
        self.assertRegex(out, r"Done in \S+: 134 tiles written to gs://out-bucket/WMTS/\{z\}/\{x\}/\{y\}")

    def test_done_markers_parse_concatenated_json(self):
        with patch.object(imagery, "call", lambda *a, **k: '{"tiles": {"20": 2}}{"tiles": {"20": 3}}\n'):
            args = imagery.parser().parse_args(RUN)
            args.staging = "gs://b/gdal-staging/x"
            self.assertEqual(imagery.tile_counts(imagery.done_markers(args, "render")), {20: 5})

    def test_run_stops_when_a_stage_fails(self):
        plan = {"config": {"destination": "gs://out-bucket/WMTS"}, "sources": 1, "chunks": 1,
                "render_tasks": 1, "reduce_parents": [[1, 1]], "source_validity": {}}
        fake = FakeGcloud(plan, fail_stage="render")
        code, _, err = self.run_fake(fake)
        self.assertEqual(code, 1)
        self.assertIn("Execution job-1 failed: Task failed.", err)
        self.assertEqual(len([c for c in fake.calls if c[3] == "execute"]), 2)

    def test_run_ignores_older_executions_of_the_same_stage(self):
        fake = FakeGcloud({})
        fake.executions.append({
            "metadata": {"name": "old", "creationTimestamp": iso(-600)},
            "spec": {"template": {"spec": {"containers": [{"args": [
                "plan", "--staging=gs://src-bucket/gdal-staging/test-01",
            ]}]}}},
        })
        args = imagery.parser().parse_args(RUN)
        args.staging = "gs://src-bucket/gdal-staging/test-01"
        with patch.object(imagery, "call", fake), patch.object(imagery.time, "sleep"), \
                patch.object(imagery, "datetime", wraps=imagery.datetime) as clock, \
                redirect_stdout(io.StringIO()):
            clock.datetime.now.return_value = NOW
            imagery.launch(args, "plan", 1)
        self.assertNotIn("old", fake.polls)

    def test_run_rejects_plan_for_other_destination(self):
        plan = {"config": {"destination": "gs://out-bucket/WMTS/other"}}
        code, _, err = self.run_fake(FakeGcloud(plan))
        self.assertEqual(code, 1)
        self.assertIn("different destination", err)

    def test_overlapping_paths_are_rejected(self):
        args = imagery.parser().parse_args([
            "run", "--source=gs://bkt/data", "--destination=gs://bkt/data/WMTS",
            "--run-id=x", "--expected-source-count=1",
        ])
        with self.assertRaisesRegex(ValueError, "overlap"):
            imagery.run_paths(args)

    def test_deploy_uses_digest_and_no_scratch_volume(self):
        args = imagery.parser().parse_args(["deploy", "--job=imagery-cache-test"])
        digest = "us-central1-docker.pkg.dev/p/r/worker@sha256:" + "a" * 64
        command = imagery.deploy_command(args, digest)
        self.assertIn(f"--image={digest}", command)
        self.assertIn("--parallelism=250", command)
        self.assertIn("--memory=2Gi", command)
        self.assertFalse(any("volume" in part for part in command))

    def test_deploy_rejects_unsupported_memory(self):
        args = imagery.parser().parse_args(["deploy", "--cpu=1", "--memory-gib=8"])
        with self.assertRaisesRegex(ValueError, "memory"):
            imagery.check_resources(args)


if __name__ == "__main__":
    unittest.main()
