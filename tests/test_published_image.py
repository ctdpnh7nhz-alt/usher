"""The published image and the one generic compose file. The release job of Tests builds the image for amd64 and arm64
and pushes it with the version and latest as tags; compose.yaml at the repository root runs that image
with nothing from the machine it runs on. The install folder's deploy/compose.yaml runs the same image at the version in USHER_VERSION.
The workflow and the files are read, not run: no registry is called."""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from tests.test_deploy_paths import ROOT

WORKFLOWS = ROOT / ".github" / "workflows"
COMPOSE = ROOT / "compose.yaml"
DOCKERFILE = ROOT / "Dockerfile"


def _tests():
    return (WORKFLOWS / "tests.yml").read_text(encoding="utf-8")


def _job(text, name):
    return re.search(rf"(?m)^  {name}:\n((?:    .*\n|\n)+)", text).group(1)


def _permissions(job):
    block = re.search(r"(?m)^    permissions:\n((?:      .*\n)+)", job)
    return dict(re.findall(r"(?m)^      ([\w-]+): (\w+)", block.group(1))) if block else {}


def _service(text):
    return re.search(r"(?m)^  usher:\n((?:    .*\n|\n)+)", text).group(1)


class ReleaseImageTests(unittest.TestCase):
    def setUp(self):
        self.job = _job(_tests(), "release")

    def test_builds_both_platforms_and_tags_the_version_and_latest(self):
        self.assertIn("--platform linux/amd64,linux/arm64", self.job)
        self.assertIn('--tag "$IMAGE:$VERSION" --tag "$IMAGE:latest"', self.job)
        self.assertIn("--push", self.job)
        self.assertIn("platforms: arm64", self.job)
        self.assertRegex(self.job, r"docker/setup-qemu-action@[0-9a-f]{40} # v\d")

    def test_image_name_comes_from_the_repository_in_lower_case(self):
        self.assertIn("name=ghcr.io/${GITHUB_REPOSITORY,,}", self.job)
        self.assertNotRegex(self.job, r"ghcr\.io/[a-z0-9-]+/[a-z0-9-]+\b")

    def test_the_image_is_built_with_its_version(self):
        self.assertIn('--build-arg "USHER_BUILD_VERSION=$VERSION"', self.job)

    def test_only_the_release_job_can_publish_a_package(self):
        text = _tests()
        for name in ("test", "merge"):
            self.assertNotIn("packages", _permissions(_job(text, name)), name)
        self.assertNotIn("buildx", _job(text, "merge"))
        self.assertEqual(_permissions(self.job), {"contents": "write", "packages": "write"})
        self.assertNotIn("secrets.", self.job)
        self.assertIn("persist-credentials: false", self.job)

    def test_the_registry_password_goes_in_on_standard_input(self):
        sign_in = re.search(r"(?m)^      - name: Sign in to the registry\n((?:        .*\n)+)", self.job).group(1)
        self.assertIn("--password-stdin", sign_in)  # never on a command line

    def test_the_image_says_where_it_came_from(self):
        for label in ("source", "revision", "version", "licenses"):
            self.assertIn(f"org.opencontainers.image.{label}=", self.job)


class DockerfileDataFolderTests(unittest.TestCase):
    def test_data_folder_belongs_to_the_user_the_image_runs_as(self):
        """A named volume copies the owner of the folder it covers, so Usher can write to a new one."""
        text = DOCKERFILE.read_text(encoding="utf-8")
        user = re.search(r"(?m)^USER (\S+)$", text).group(1)
        self.assertEqual(user, "1000:1001")
        self.assertRegex(text, rf"(?m)^RUN mkdir /data && chown {user} /data$")
        self.assertLess(text.index("chown"), text.index("USER 1000"))  # root makes it, then the image drops to the user


class ListensInsideTheContainerTests(unittest.TestCase):
    """The image listens on all addresses so the published port reaches it; who can reach that port is the compose
    file's decision, and a compose file that shares the host's network must not inherit the wide default."""

    def test_the_image_listens_on_all_addresses_by_default(self):
        self.assertRegex(DOCKERFILE.read_text(encoding="utf-8"), r"(?m)^    USHER_BIND=0\.0\.0\.0:8484$")

    def test_the_published_compose_file_leaves_the_default_alone_and_publishes_on_loopback_only(self):
        service = _service(COMPOSE.read_text(encoding="utf-8"))
        self.assertNotIn("USHER_BIND", service)
        self.assertEqual(re.findall(r'(?m)^      - "([^"]*:\d+:\d+)"$', service), ["127.0.0.1:8484:8484"])

    def test_the_host_networked_install_keeps_loopback(self):
        mine = (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("    network_mode: host\n", mine)
        self.assertIn("      - USHER_BIND=127.0.0.1:8484\n", mine)

    def test_the_weekly_check_on_the_host_network_keeps_loopback(self):
        text = (ROOT / ".github" / "workflows" / "weekly-checks.yml").read_text(encoding="utf-8")
        run = re.search(r"docker run [^\n]*--network host(?:[^\n]*\\\n)*[^\n]*", text).group(0)
        self.assertIn("-e USHER_BIND=127.0.0.1:8484", run)


class GenericComposeTests(unittest.TestCase):
    def setUp(self):
        self.text = COMPOSE.read_text(encoding="utf-8")
        self.service = _service(self.text)

    def test_runs_the_published_image_not_a_build(self):
        self.assertRegex(self.service, r"(?m)^    image: ghcr\.io/[\w.-]+/usher:\$\{USHER_VERSION:-latest\}$")
        self.assertNotRegex(self.text, r"(?m)^\s+build:")
        self.assertNotRegex(self.text, r"(?m)^\s*(include|extends):")  # one self-contained file, no remote parts

    def test_port_is_reachable_from_this_machine_only(self):
        self.assertIn('      - "127.0.0.1:8484:8484"', self.service)
        self.assertNotIn("network_mode", self.service)
        self.assertEqual(re.findall(r'(?m)^      - "([^"]*:\d+:\d+)"$', self.service), ["127.0.0.1:8484:8484"])

    def test_keeps_the_hardening_of_the_maintainers_file(self):
        mine = (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
        for line in (
            '    user: "1000:1001"',
            "    read_only: true",
            "    tmpfs: [/tmp]",
            "    cap_drop: [ALL]",
            '    security_opt: ["no-new-privileges:true"]',
            "    mem_limit: 256m",
            "    pids_limit: 128",
        ):
            self.assertIn(line + "\n", self.service, line)
            self.assertIn(line + "\n", mine, line)  # the two files don't drift apart

    def test_mounts_one_named_volume_and_nothing_from_the_host(self):
        self.assertEqual(re.findall(r"(?m)^      - (\S+):/\S+$", self.service), ["usher-data"])
        self.assertRegex(self.text, r"(?m)^volumes:\n  usher-data:\n")
        self.assertNotIn("docker.sock", self.text)
        self.assertNotIn("env_file", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s+- [./~$]\S*:/")  # no folder or file of this machine
        self.assertNotRegex(self.text, r"/srv/|/opt/|/home/|/etc/|/var/")

    def test_settings_file_is_in_the_data_volume(self):
        self.assertIn("      - USHER_CONFIG=/data/usher.toml", self.service)

    def test_health_check_is_the_dockerfiles_with_a_quick_start(self):
        found = re.search(r"(?m)^HEALTHCHECK (.*?) \\\n\s*CMD (\[.*\])$", DOCKERFILE.read_text(encoding="utf-8"))
        image = dict(re.findall(r"--([a-z-]+)=(\S+)", found.group(1)))
        block = self.service.split("    healthcheck:\n", 1)[1]
        health = dict(re.findall(r"^      (\w+): (.+)$", re.match(r"(?:      .*\n)*", block).group(0), re.M))
        self.assertEqual(json.loads(health.pop("test")), ["CMD", *json.loads(found.group(2))])
        self.assertEqual(health.pop("start_interval"), "2s")
        self.assertEqual(health, {k.replace("-", "_"): v for k, v in image.items()})

    def test_reaches_apps_on_this_machine_by_a_name_not_by_host_networking(self):
        self.assertIn('      - "host.docker.internal:host-gateway"', self.service)

    def test_the_install_folders_file_runs_the_same_image_at_the_version_in_env(self):
        mine = (ROOT / "deploy" / "compose.yaml").read_text(encoding="utf-8")
        image = re.search(r"(?m)^    image: (\S+)$", self.service).group(1)
        self.assertIn(f"    image: {image}\n", mine)  # the same name, and USHER_VERSION picks the version
        self.assertNotRegex(mine, r"(?m)^\s+build:")
        self.assertNotIn("usher:local", mine)

    @unittest.skipUnless(shutil.which("docker"), "needs docker compose")
    def test_compose_accepts_the_file_as_it_is_with_no_other_file_beside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            shutil.copy(COMPOSE, Path(tmp) / "compose.yaml")
            run = subprocess.run(["docker", "compose", "config", "--format", "json"], cwd=tmp, capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            service = json.loads(run.stdout)["services"]["usher"]
            self.assertTrue(service["image"].endswith("/usher:latest"))
            self.assertEqual([(p["host_ip"], p["target"]) for p in service["ports"]], [("127.0.0.1", 8484)])
            self.assertEqual([v["type"] for v in service["volumes"]], ["volume"])


if __name__ == "__main__":
    unittest.main()
