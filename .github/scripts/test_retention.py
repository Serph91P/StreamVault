import unittest
from subprocess import CompletedProcess
from unittest.mock import patch

import retention as r

REPO = 823782884


def run(n, branch="develop", source=REPO, workflow=238197179, status="completed"):
    return dict(
        id=n,
        workflow_id=workflow,
        head_repository={"id": source} if source else None,
        repository={"id": REPO},
        head_branch=branch,
        status=status,
        run_number=n,
        run_attempt=1,
    )


def artifact(n):
    return dict(
        id=100 + n,
        expired=False,
        size_in_bytes=10,
        name="backend-test-results",
        workflow_run=dict(
            id=n, repository_id=REPO, head_repository_id=REPO, head_branch="develop"
        ),
    )


class Policy(unittest.TestCase):
    def test_only_older_completed_numbers_with_two_witnesses(self):
        runs = [
            run(10, status="queued"),
            run(9, source=None),
            run(8, source=1),
            run(7, workflow=114530715),
            run(6, branch="Develop"),
            run(5),
            run(4),
            run(3, status="in_progress"),
            dict(run(2), run_attempt=4),
        ]
        artifacts = [artifact(n) for n in range(1, 11)]
        artifacts += [
            dict(artifact(2), expired=True),
            dict(artifact(2), workflow_run=None),
        ]
        self.assertEqual(
            list(r.candidates(runs, artifacts)), [(artifact(2), runs[-1], runs[5:7])]
        )

    def test_pagination_requires_stable_complete_inventory(self):
        rows = [run(i + 1) for i in range(101)]
        first = dict(total_count=101, workflow_runs=rows[:100])
        for last in [[], rows[:1], rows[100:]]:
            pages = iter([first, dict(total_count=101, workflow_runs=last)])
            if last == rows[100:]:
                self.assertEqual(
                    r.pages(lambda path: next(pages), "runs", "workflow_runs"), rows
                )
            else:
                with self.assertRaises(RuntimeError):
                    r.pages(lambda path: next(pages), "runs", "workflow_runs")

    def test_short_artifact_page_stops_before_history_or_deletes(self):
        paths = []

        def request(path, method="GET"):
            self.assertEqual(method, "GET")
            paths.append(path)
            if not path.startswith("actions/artifacts?"):
                self.fail("unexpected lookup before artifact inventory: " + path)
            start = (len(paths) - 1) * 100
            return dict(
                total_count=770,
                artifacts=[artifact(i) for i in range(start, min(start + 100, 765))],
            )

        with self.assertRaisesRegex(
            RuntimeError, "artifacts page 8: expected 70, got 65"
        ):
            r.clean(request, True)
        self.assertEqual(len(paths), 8)

    def test_retry_get_only(self):
        fail = CompletedProcess([], 1, "HTTP/2.0 503 Unavailable\n\n{}")
        ok = CompletedProcess([], 0, 'HTTP/2.0 200 OK\n\n{"ok":true}')
        with (
            patch.object(r.time, "sleep"),
            patch.object(r.subprocess, "run", side_effect=[fail, ok, fail]) as call,
        ):
            self.assertEqual(r.api("actions/runs"), {"ok": True})
            with self.assertRaises(RuntimeError):
                r.api("actions/artifacts/3", "DELETE")
            self.assertEqual(call.call_count, 3)

    def test_rate_limit_responses_abort_without_retry(self):
        for status in (403, 429):
            for headers in (
                "",
                "\nRetry-After: 15",
                "\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: 4102444800",
                "\nRetry-After: 1\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: 4102444800",
                "\nRetry-After: 1.5",
                "\nX-RateLimit-Remaining: 0\nX-RateLimit-Reset: invalid",
            ):
                with (
                    self.subTest(status=status, headers=headers),
                    patch.object(r.time, "sleep") as sleep,
                    patch.object(
                        r.subprocess,
                        "run",
                        return_value=CompletedProcess(
                            [], 1, f"HTTP/2.0 {status}{headers}\n\n{{}}"
                        ),
                    ) as call,
                ):
                    with self.assertRaisesRegex(
                        RuntimeError, f"HTTP {status}.*fresh inventory"
                    ):
                        r.api("actions/runs")
                    call.assert_called_once()
                    sleep.assert_not_called()

    def test_rate_limited_delete_is_not_replayed(self):
        fail = CompletedProcess([], 1, "HTTP/2.0 429\nRetry-After: 15\n\n{}")
        with (
            patch.object(r.time, "sleep") as sleep,
            patch.object(r.subprocess, "run", return_value=fail) as call,
        ):
            with self.assertRaisesRegex(RuntimeError, "DELETE .*HTTP 429"):
                r.api("actions/artifacts/3", "DELETE")
            call.assert_called_once()
            sleep.assert_not_called()

    def exercise(self, apply=False, changed=None, reopened=False, artifacts=None):
        runs = [dict(run(1), conclusion="failure"), run(2), run(3)]
        if artifacts is None:
            artifacts = [artifact(1)]
        caches = [
            dict(id=i, ref=ref, size_in_bytes=20)
            for i, ref in enumerate(
                [
                    "refs/heads/main",
                    "refs/pull/3/head",
                    "refs/pull/3/merge-extra",
                    "refs/pull/3/merge",
                    "refs/pull/4/merge",
                ],
                1,
            )
        ]
        deletes = []
        seen = set()

        def request(path, method="GET"):
            if method == "DELETE":
                deletes.append(path)
                return
            if path.startswith("pulls/"):
                number = int(path.split("/")[-1])
                closed = number == 3 and not (reopened and number in seen)
                seen.add(number)
                return dict(
                    number=number,
                    state="closed" if closed else "open",
                    base={"repo": {"id": REPO}},
                )
            if path.startswith("actions/runs/"):
                n = int(path.split("/")[-1])
                return dict(run(n), **(changed or {}).get(n, {}))
            field, rows = {
                "actions/runs": ("workflow_runs", runs),
                "actions/artifacts": ("artifacts", artifacts),
                "actions/caches": ("actions_caches", caches),
            }[path.split("?")[0]]
            return {field: rows, "total_count": len(rows)}

        with patch.object(r.time, "sleep"):
            report = r.clean(request, apply)
        return report, deletes

    def test_preview_and_exact_id_deletes(self):
        report, deletes = self.exercise()
        self.assertEqual(deletes, [])
        self.assertEqual((report["artifact_bytes"], report["cache_bytes"]), (10, 20))
        self.assertCountEqual(
            self.exercise(True)[1], ["actions/artifacts/101", "actions/caches/4"]
        )

    def test_failed_run_keeps_unexpired_baseline_for_consumer_only_rerun(self):
        # A later Backend Tests rerun downloads the earlier successful job's upload.
        baseline = dict(artifact(1), id=201, name="backend-base-coverage")
        report, deletes = self.exercise(True, artifacts=[baseline, artifact(1)])
        self.assertCountEqual(deletes, ["actions/artifacts/101", "actions/caches/4"])
        self.assertEqual(
            (report["artifact_candidates"], report["artifact_bytes"]), (1, 10)
        )

    def test_reopened_or_rerunning_target_or_witness(self):
        for change in [
            {1: {"status": "queued"}},
            {1: {"run_attempt": 2}},
            {2: {"status": "in_progress"}},
            {3: {"head_repository": None}},
        ]:
            self.assertEqual(self.exercise(True, change, True)[1], [])

    def test_artifact_metadata_cannot_override_run_identity(self):
        rows = [run(1), run(2), run(3)]
        for change in [
            dict(repository_id=42),
            dict(head_repository_id=42),
            dict(head_branch="other"),
        ]:
            item = artifact(1)
            item["workflow_run"].update(change)
            self.assertEqual(list(r.candidates(rows, [item])), [])

    def test_restart_after_partial_failure(self):
        items = [artifact(1), artifact(2)]
        runs = [run(n) for n in range(1, 5)]
        calls = []

        def request(path, method="GET"):
            if method == "DELETE":
                calls.append(path)
                if len(calls) == 2:
                    raise RuntimeError("interrupted")
                items.pop(0)
                return
            if path.startswith("actions/runs/"):
                return run(int(path.split("/")[-1]))
            if path.startswith("actions/runs?"):
                return dict(total_count=len(runs), workflow_runs=runs)
            if path.startswith("actions/artifacts?"):
                return dict(total_count=len(items), artifacts=items.copy())
            return dict(total_count=0, actions_caches=[])

        with patch.object(r.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                r.clean(request, True)
            self.assertEqual(r.clean(request, True)["deleted"], 1)
            self.assertEqual(r.clean(request, True)["deleted"], 0)
        self.assertEqual(
            calls,
            ["actions/artifacts/101", "actions/artifacts/102", "actions/artifacts/102"],
        )
