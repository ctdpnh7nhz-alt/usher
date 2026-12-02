"""Tests, merge and release are one workflow: a merge made with the workflow's own token doesn't count as a push,
so the merge job starts Tests on main itself, and the release job there makes the release."""

import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

from tests.test_public_conventions import ATTRIBUTION

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


def _read(name):
    return (WORKFLOWS / name).read_text(encoding="utf-8")


def _on_block(text):
    return re.search(r"^on:\n((?:[ #].*\n)+)", text, re.M).group(1)


def _job(text, name):
    return re.search(rf"(?m)^  {name}:\n((?:    .*\n|\n)+)", text).group(1)


class MergeAndReleaseChainTests(unittest.TestCase):
    def test_tests_can_be_started_by_hand(self):
        self.assertRegex(_on_block(_read("tests.yml")), r"(?m)^  workflow_dispatch:")

    def test_the_other_workflows_for_merging_and_releasing_are_gone(self):
        for name in ("auto-merge.yml", "promote.yml", "release.yml"):
            self.assertFalse((WORKFLOWS / name).exists(), name)
        scripts = WORKFLOWS.parent / "scripts"
        for name in ("app_token", "merge_report", "pr_gates", "prepare_release", "release_gate", "release_notes"):
            self.assertFalse((scripts / f"{name}.py").exists(), name)
        self.assertNotIn("stable", _read("tests.yml").replace("unstable", ""))

    def test_the_merge_job_waits_for_tests_and_only_merges_this_repositorys_branches(self):
        job = _job(_read("tests.yml"), "merge")
        self.assertRegex(job, r"(?m)^    needs: \[test\]$")
        cond = job.split("    if: >-\n", 1)[1].split("    runs-on", 1)[0]
        self.assertIn("github.event_name == 'pull_request'", cond)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", cond)
        self.assertIn("!= 'dependabot[bot]'", cond)  # its token only reads
        self.assertIn('--match-head-commit "$SHA"', job)
        self.assertIn("SHA: ${{ github.event.pull_request.head.sha }}", job)
        self.assertIn('index("hold")', job)

    def test_the_merge_job_starts_tests_on_main(self):
        job = _job(_read("tests.yml"), "merge")
        self.assertIn("gh workflow run tests.yml --ref main", job)
        self.assertRegex(job, r"(?m)^      actions: write\b")
        # Last, after the issues are closed, so a failure there loses neither.
        self.assertGreater(job.index("gh workflow run tests.yml --ref main"), job.index("state_reason=completed"))

    def test_the_merge_job_leaves_a_change_to_the_workflows_to_a_person(self):
        """It runs from the pull request's own copy of the workflow, which could otherwise change its own gate."""
        job = _job(_read("tests.yml"), "merge")
        self.assertIn("pulls/$NUMBER/files", job)
        self.assertIn(r"^(\.github/workflows/|tools/identifying_details\.py$)", job)
        self.assertLess(job.index("pulls/$NUMBER/files"), job.index("gh pr merge"))

    def test_a_release_is_only_made_for_mains_newest_commit_and_only_once(self):
        job = _job(_read("tests.yml"), "release")
        self.assertIn('commits/main" --jq .sha', job)
        self.assertIn('git tag --points-at "$GITHUB_SHA"', job)
        for step in ("Sign in to the registry", "Set up emulation", "Build and publish", "Publish the release"):
            found = re.search(rf"(?m)^      - name: {step}.*\n((?:        .*\n)+)", job)
            self.assertIn("steps.version.outputs.release == 'yes'", found.group(1), step)

    def test_the_release_job_runs_on_main_after_tests_with_only_its_own_permissions(self):
        job = _job(_read("tests.yml"), "release")
        self.assertRegex(job, r"(?m)^    needs: \[test\]$")
        cond = re.search(r"(?m)^    if: (.*)$", job).group(1)
        self.assertIn("github.ref == 'refs/heads/main'", cond)
        self.assertIn("github.event_name != 'pull_request'", cond)
        self.assertEqual(re.findall(r"(?m)^      (\w[\w-]*): (read|write)", job), [("contents", "write"), ("packages", "write")])
        self.assertIn("group: release\n", job)
        self.assertIn("cancel-in-progress: false", job)

    def test_a_release_bumps_the_latest_tag_builds_the_image_and_makes_the_release_with_generated_notes(self):
        job = _job(_read("tests.yml"), "release")
        self.assertIn("git tag --list 'v[0-9]*.[0-9]*.[0-9]*' --sort=-v:refname", job)
        self.assertIn("$((patch + 1))", job)
        self.assertIn('--build-arg "USHER_BUILD_VERSION=$VERSION"', job)
        self.assertIn('--tag "$IMAGE:$VERSION" --tag "$IMAGE:latest"', job)
        self.assertIn("--generate-notes", job)
        self.assertIn('--target "$GITHUB_SHA"', job)
        # The image comes first: a failed build leaves no tag, so the next run takes the same number.
        self.assertLess(job.index("buildx build"), job.index("gh release create"))

    def test_nothing_is_committed_or_attested(self):
        text = _read("tests.yml")
        for word in ("git push", "git commit", "attest", "id-token", "app_token"):
            self.assertNotIn(word, text, word)

    def test_the_version_comes_from_the_build_not_the_repository(self):
        dockerfile = (WORKFLOWS.parent.parent / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG USHER_BUILD_VERSION", dockerfile)
        self.assertIn("ENV USHER_BUILD_VERSION=", dockerfile)
        init = (WORKFLOWS.parent.parent / "usher" / "__init__.py").read_text(encoding="utf-8")
        self.assertNotRegex(init, r'__version__ = "\d')
        self.assertFalse((WORKFLOWS.parent.parent / "CHANGELOG.md").exists())

    def test_the_merge_closes_the_issues_a_pr_fixes(self):
        """A merge made with the workflow's own token doesn't close `Fixes #n` issues by itself."""
        job = _job(_read("tests.yml"), "merge")
        self.assertIn("issues: write", job)
        self.assertRegex(job, r"fix\(e\[sd\]\)\?")
        self.assertRegex(job, r"close\[sd\]\?")
        self.assertRegex(job, r"resolve\[sd\]\?")
        self.assertIn("state_reason=completed", job)

    def test_merged_branches_are_deleted(self):
        self.assertEqual(_job(_read("tests.yml"), "merge").count('git/refs/heads/$BRANCH"'), 1)


def _jobs(text):
    """The names of a workflow's jobs."""
    block = re.search(r"(?m)^jobs:\n((?:[ #].*\n|\n)+)", text).group(1)
    return re.findall(r"(?m)^  ([\w-]+):$", block)


class ActionsMinutesTests(unittest.TestCase):
    """Each job sets up a runner of its own, so CI runs as few jobs as it can."""

    def test_tests_and_privacy_check_are_one_job(self):
        text = _read("tests.yml")
        self.assertEqual(_jobs(text), ["test", "merge", "release"])
        test_job = re.search(r"(?m)^  test:\n((?:    .*\n|\n)+)", text).group(1)
        self.assertIn("coverage run -m unittest discover -s tests -t .", test_job)
        self.assertIn("PRIVACY_PATTERNS", test_job)
        self.assertIn("if: github.actor != 'dependabot[bot]'", test_job)

    def test_pip_installs_from_cache(self):
        text = _read("tests.yml")
        self.assertRegex(text, r"(?m)^          cache: pip$")
        self.assertIn("requirements.txt\n            requirements-dev.txt", text)

    def test_new_push_cancels_pull_request_run_but_never_main(self):
        text = _read("tests.yml")
        block = re.search(r"(?m)^concurrency:\n((?:  .*\n)+)", text)
        self.assertIsNotNone(block, "Tests has no workflow-level concurrency")
        block = block.group(1)
        self.assertIn("cancel-in-progress: ${{ github.event_name == 'pull_request' && github.event.action != 'edited' }}", block)
        # Runs on main get a group each (run_id), so a later one can't cancel or replace a pending release.
        self.assertIn("github.event_name == 'pull_request' && github.ref || github.run_id", block)

    def test_dependabot_is_monthly_and_grouped(self):
        text = (WORKFLOWS.parent / "dependabot.yml").read_text(encoding="utf-8")
        ecosystems = re.findall(r"(?m)^  - package-ecosystem: (\S+)$", text)
        self.assertEqual(sorted(ecosystems), ["docker", "github-actions", "pip"])
        self.assertEqual(text.count("interval: monthly"), len(ecosystems))
        self.assertNotIn("interval: weekly", text)
        self.assertNotIn("interval: daily", text)
        self.assertEqual(len(re.findall(r'(?m)^        patterns: \["\*"\]$', text)), len(ecosystems))


class UpstreamCheckTests(unittest.TestCase):
    """The weekly check against the latest releases is one job, and only ever opens one issue."""

    def setUp(self):
        self.text = _read("upstream-check.yml")

    def test_runs_weekly_monthly_and_by_hand_in_one_job(self):
        on = _on_block(self.text)
        self.assertEqual(len(re.findall(r"- cron:", on)), 2)
        self.assertRegex(on, r"(?m)^  workflow_dispatch:")
        self.assertEqual(_jobs(self.text), ["upstream"])

    def test_issue_is_opened_updated_and_closed_by_label(self):
        self.assertIn("labels=$label&state=open", self.text)
        self.assertIn("state=closed -f state_reason=completed", self.text)
        self.assertRegex(_read("labels.yml"), r"gh label create upstream .*--force")
        self.assertRegex(_read("labels.yml"), r"gh label create upstream-beta .*--force")

    def test_betas_only_comment(self):
        beta = self.text[self.text.index('if [ "$CHANNEL" = beta ]; then\n            # Betas only') :]
        beta = beta[: beta.index("elif")]
        self.assertNotIn("state=closed", beta)
        self.assertNotIn("PATCH", beta)

    def test_new_releases_get_their_own_issues_on_the_latest_images_only(self):
        step = self.text[self.text.index("- name: Open or close the release issues") :]
        step = step[: step.index("- name:", 1)]
        self.assertIn("env.CHANNEL != 'beta'", step)
        self.assertIn("always()", step)  # also when the contract check fails, so the issue links the failure
        self.assertIn('python3 -m tests.upstream_releases "$RUNNER_TEMP/out/results.json"', step)
        self.assertLess(self.text.index("- name: Open, update or close the issue"), self.text.index("- name: Open or close the release issues"))
        self.assertRegex(_read("labels.yml"), r"gh label create upstream-release .*--force")

    def test_image_overrides_are_checked_and_never_in_a_shell_line(self):
        self.assertNotIn("${{ inputs.", re.sub(r"(?m)^      \w+: \$\{\{ inputs\.\w+ \}\}$", "", self.text))
        self.assertIn("Not an image name", self.text)

    def test_seeded_jellyfin_key_reaches_the_later_steps(self):
        # A step's environment file is read when that step ends, so only the seeding step's own file carries the key on.
        seed = self.text[self.text.index("- name: Seed minimal settings") :]
        seed = seed[: seed.index("- name:", 1)]
        self.assertIn('UPSTREAM_ENV_FILE="$GITHUB_ENV" python3 -m tests.upstream_seed', seed)
        self.assertNotRegex(self.text[: self.text.index("- name: Seed minimal settings")], r"UPSTREAM_ENV_FILE=")

    def test_runs_only_the_contract_checks(self):
        self.assertIn("python3 -m tests.upstream_seed", self.text)
        self.assertIn("python3 -m tests.upstream_check", self.text)
        self.assertNotIn("secrets.", self.text)


class IncompatibleVersionFormTests(unittest.TestCase):
    def test_form_asks_for_app_versions_and_status_details(self):
        text = (WORKFLOWS.parent / "ISSUE_TEMPLATE" / "incompatible.yml").read_text(encoding="utf-8")
        self.assertIn("name: Doesn't work with my version of", text)
        self.assertIn("labels: [bug]", text)
        for field in ("app_version", "usher_version", "details"):
            self.assertIn(f"id: {field}", text)
        self.assertIn("Status", text)


class SquashMergeTests(unittest.TestCase):
    """Each pull request lands on main as one commit: its title, Summary and Fixes lines, nothing collected from its commits."""

    def setUp(self):
        self.text = _job(_read("tests.yml"), "merge")

    def test_merges_as_one_squash_commit(self):
        merges = re.findall(r"gh pr merge .*", self.text)
        self.assertEqual(len(merges), 1)
        self.assertIn("--squash", merges[0])
        self.assertNotRegex(self.text, r"--merge\b|--rebase\b")

    def test_message_is_the_title_and_a_short_body(self):
        merge = re.search(r"gh pr merge .*", self.text).group(0)
        self.assertIn('--subject "$title (#$NUMBER)"', merge)
        self.assertIn('--body-file "$RUNNER_TEMP/message"', merge)
        self.assertIn('keep = ($0 == "## Summary")', self.text)  # the description's Summary, not all of it

    def test_no_author_address_is_passed_or_printed(self):
        # GitHub rejects an author address that isn't the token's own account; the author is the pull request's.
        self.assertNotIn("--author-email", self.text)
        self.assertNotIn("COMMIT_AUTHOR_EMAIL", self.text)
        self.assertNotIn("AUTHOR_EMAIL", self.text)
        self.assertNotRegex(self.text, r"[\w.+-]+@[\w-]+\.\w+")  # never an address written in the repo

    def _message(self, description, fixed):
        """Runs the workflow's own message build on this description and these fixed issues."""
        start = self.text.index("summary=$(")
        end = self.text.index('> "$RUNNER_TEMP/message"') + len('> "$RUNNER_TEMP/message"')
        script = textwrap.dedent("          " + self.text[start:end])
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "description").write_text(description, encoding="utf-8")
            subprocess.run(
                ["bash", "-e", "-o", "pipefail", "-c", script],
                env={"PATH": "/usr/bin:/bin", "RUNNER_TEMP": folder, "fixed": fixed},
                check=True,
            )
            return (Path(folder) / "message").read_text(encoding="utf-8")

    def test_message_is_the_summary_then_the_fixes_lines(self):
        description = "## Summary\n\n<!-- the template's note -->\nA change.\n\n## What changed\n\nDetails.\n\nFixes #7\nFixes #9\n"
        self.assertEqual(self._message(description, "7 9"), "A change.\n\nFixes #7\nFixes #9\n")

    def test_collects_no_trailers_from_the_commits(self):
        self.assertNotRegex(self.text, ATTRIBUTION)
        self.assertNotIn("co_authors", self.text)
        build = self.text[self.text.index("summary=$(") : self.text.index("gh pr merge")]
        self.assertIn('echo "Fixes #$issue"', build)
        self.assertIn('> "$RUNNER_TEMP/message"', build)
        self.assertNotIn("RUNNER_TEMP/commits", build)

    def test_no_pull_request_text_in_a_shell_line(self):
        self.assertNotIn("${{ github.event.pull_request.title", self.text)
        self.assertNotIn("${{ github.event.pull_request.body", self.text)


class TypeLabelTests(unittest.TestCase):
    def test_pull_request_takes_its_issues_type_labels(self):
        text = _job(_read("tests.yml"), "merge")
        self.assertIn("grep -xE 'bug|enhancement|feature'", text)
        self.assertIn('issues/$NUMBER/labels" -f "labels[]=$label"', text)
        # Labelled before merging, so the merged pull request can be filtered by type at once.
        self.assertLess(text.index('issues/$NUMBER/labels"'), text.index("gh pr merge"))


class DependabotTests(unittest.TestCase):
    """Dependabot's token can only read, so a person merges its pull requests; the merge job never takes one."""

    def test_dependabot_pull_requests_are_left_for_a_person(self):
        self.assertIn("github.event.pull_request.user.login != 'dependabot[bot]'", _job(_read("tests.yml"), "merge"))

    def test_hold_label_is_kept(self):
        self.assertRegex(_read("labels.yml"), r"gh label create hold .*--force")

    def test_the_rule_is_written_next_to_the_dependabot_notes(self):
        notes = (WORKFLOWS.parent / "dependabot.yml").read_text(encoding="utf-8")
        self.assertIn("by hand", notes)


class PriorityLabelTests(unittest.TestCase):
    """The Labels workflow creates the priority labels the issue rules use, so a new repository has them."""

    def test_labels_workflow_creates_the_priority_labels(self):
        text = _read("labels.yml")
        for label in ("P1", "P2", "P3"):
            self.assertRegex(text, rf"gh label create {label} .*--description \"Priority \d: .*--force")


class NeedsServerLabelTests(unittest.TestCase):
    """A pull request that needs a step on the server is labelled needs-server by itself."""

    SERVER_FILES = ("Dockerfile", "deploy/compose.yaml", "deploy/usher-update", "deploy/usher-autodeploy.*")

    def test_label_is_created(self):
        self.assertRegex(_read("labels.yml"), r"gh label create needs-server .*--force")

    def test_workflow_labels_prs_touching_server_files(self):
        text = _read("needs-server.yml")
        on = _on_block(text)
        self.assertIn("pull_request:", on)
        for path in self.SERVER_FILES:
            self.assertIn(f"- {path}", on)
        self.assertIn("pull-requests: write", text)
        self.assertIn("/labels", text)
        self.assertIn("needs-server", text)
        self.assertNotIn("${{ github.event.pull_request.title", text)  # never put PR text in a shell line


if __name__ == "__main__":
    unittest.main()
