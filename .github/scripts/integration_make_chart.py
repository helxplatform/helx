"""Make-level smoke tests of what only the root Makefile does without a registry,
cluster, or venv setup.

Does utilize real git and a Git remote, but it's a local bare repository created next
to the checkout. Only tests what only the Makefile does, which no unit test can reach:
Make variables reaching .github/scripts/local.py as arguments, its shell output
surviving eval with spaces in paths, exit codes stopping recipes, the loop in
build-helx-images, load-helx-images and push-helx-images that runs docker or kind once
per image, and the y/N deploy prompt. The decisions themselves are unit-tested in
.github/scripts/test_local.py.

Writing a new test:
- New tests for build-helx-images, load-helx-images, and push-helx-images go in
  ImageTargetTests, tests for build-helx-chart go in ChartBuildTests, and tests for
  helm-deploy-from-ghcr and helm-deploy-from-local go in DeployTests.
- self.make("build-helx-images", "SERVICES=worker", "TAG=t1") runs
  make build-helx-images SERVICES=worker TAG=t1
- self.make fails the test if make fails (exits non-zero), and
  self.make_fails fails the test if make succeeds. Either way the failure message
  shows everything make printed. Both hand back the finished run (a MakeRun), so
  the test can go on to check what happened.
- run.output is everything the run printed, normal output and error messages mixed in
  the order they appeared, including messages from local.py. run.calls("docker") is
  a list with one entry per docker command the run made, in order. Each entry is that
  command's arguments without the tool name, so
  `docker image inspect localhost:5000/worker:t1` shows up as
  `["image", "inspect", "localhost:5000/worker:t1"]`. An empty list means the tool never
  ran, which is how a test proves nothing was built, pushed or installed.
- Names you can pass: "helm", "kubectl", "docker", "kind", "builder" (the chart
  builder) and "ci.py". The targets these tests run never call ci.py now that
  local.py does that work, and the real chart builder, which does call ci.py, is
  swapped for the fake one. It's included in the fake tools to ensure it's never called
  from the Make targets.
- Potential gotcha: a run can only use the tools in the fixture's
  `bin` folder, because PATH is set to that folder alone. If a recipe starts using
  a new command, the tests fail with command not found until it is added there,
  either as a real tool (REAL_TOOLS) or as a fake (FAKE_COMMANDS plus a function
  in fake_tools.py).
- After every run, in self.make and self.make_fails alike, the test fails if any call
  was marked, and the message shows the whole make output. Why it matters: some recipes
  ignore a failed command, for example build-helx-chart only prints a warning when its
  unreleased-images check fails, so a wrong call there would otherwise fail quietly and
  the test would still pass. If the Makefile is meant to make the new call, teach the
  fake about it in fake_tools.py.
- built_images(run.calls("docker")) keeps only the docker build commands and
  returns the image name each one was given after -t, for example
  ["containers.renci.org/helxplatform/worker:t1"]. Use it when a test cares which
  images were built rather than every build flag;
  test_build_with_services_all_builds_every_image_at_harbor is an example.

Runs in `make ci-tests-all`.
"""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
FAKE_TOOLS = Path(__file__).with_name("fake_tools.py")
LOCAL = ROOT / ".github/scripts/local.py"
UMBRELLA = "deploy/helm/helx-chart"
HARBOR = "containers.renci.org/helxplatform"
# Real programs the recipes may run. No helm, kubectl, docker, cluster tool, or
# network client is among them.
REAL_TOOLS = ("make", "bash", "awk", "echo", "git")
# Programs replaced by fake_tools.py. ci.py is faked too; see add_tools.
FAKE_COMMANDS = ("helm", "kubectl", "docker", "kind", "builder")

IMAGES_YAML = f"""\
registry: {HARBOR}
images:
  - name: api
    component: api
    chart: services/api/chart
    repository: api
    context: services/api
    dockerfile: services/api/Dockerfile
    sources: [services/api]
    excludes: []
  - name: worker
    component: worker
    chart: services/worker/chart
    repository: worker
    context: services/worker
    dockerfile: services/worker/Dockerfile
    sources: [services/worker]
    excludes: []
  - name: worker-sidecar
    component: worker
    chart: services/worker/chart
    repository: worker/sidecar
    tag_path: sidecar.image.tag
    context: services/worker/side car
    dockerfile: services/worker/side car/Dockerfile
    sources: [services/worker]
    excludes: []
"""

# The umbrella's dependencies. Its Chart.lock holds the same list.
UMBRELLA_DEPENDENCIES = """\
dependencies:
  - name: api
    version: 1.0.0
    repository: oci://example.invalid/charts
  - name: worker
    version: 2.0.0
    repository: oci://example.invalid/charts
"""


def write(root, path, contents=""):
    path = root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents)
    return path


def git(root, *args):
    return subprocess.run(
        ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.invalid", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(root.parent),
            "GIT_CONFIG_NOSYSTEM": "1",
        },
    ).stdout


def set_umbrella_version(root, version):
    write(
        root,
        f"{UMBRELLA}/Chart.yaml",
        f"apiVersion: v2\nname: helx\nversion: {version}\n{UMBRELLA_DEPENDENCIES}",
    )


def set_chart(root, component, version, app_version):
    write(
        root,
        f"services/{component}/chart/Chart.yaml",
        f'apiVersion: v2\nname: {component}\nversion: {version}\nappVersion: "{app_version}"\n',
    )


def built_images(docker_calls):
    # In each "docker build" command, the image name is the word after -t.
    return [args[args.index("-t") + 1] for args in docker_calls if args[0] == "build"]


def add_tools(bin_dir):
    bin_dir.mkdir(parents=True)
    for name in REAL_TOOLS:
        (bin_dir / name).symlink_to(shutil.which(name))
    for name in FAKE_COMMANDS:
        # For example, bin/docker runs: python fake_tools.py docker <its arguments>
        write(
            bin_dir,
            name,
            "#!/bin/sh\n"
            f'exec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_TOOLS))} {name} "$@"\n',
        ).chmod(0o755)
    # Make runs ci.py as $(PYTHON) $(CI_SCRIPT), so this fake must be Python, not shell.
    write(
        bin_dir,
        "ci.py",
        "import os, sys\n"
        f"os.execv(sys.executable, [sys.executable, {str(FAKE_TOOLS)!r}, 'ci.py', *sys.argv[1:]])\n",
    )


def build_fixture(temp):
    root = temp / "work"
    add_tools(root / "bin")
    (root / "Makefile").symlink_to(ROOT / "Makefile")
    help_awk = Path("deploy/local-dev/make-help.awk")
    (root / help_awk).parent.mkdir(parents=True)
    (root / help_awk).symlink_to(ROOT / help_awk)
    # Not executable: the Makefile must invoke the builder through bash.
    write(root, "builder.sh", 'exec builder "$@"\n')
    # The list of values files both deploy targets pass to Helm.
    write(
        root, "deploy/local-dev/local-values-files.env", "# local settings\nbase.yaml\n"
    )
    write(root, "base.yaml", "{}\n")

    write(root, ".github/ci/images.yaml", IMAGES_YAML)
    set_umbrella_version(root, "9.0.0")
    write(root, f"{UMBRELLA}/Chart.lock", UMBRELLA_DEPENDENCIES)
    write(
        root,
        f"{UMBRELLA}/values.yaml",
        "api:\n  enabled: true\nworker:\n  enabled: true\n",
    )
    set_chart(root, "api", "1.0.0", "1.0.0")
    write(root, "services/api/chart/values.yaml", 'image:\n  tag: ""\n')
    set_chart(root, "worker", "2.0.0", "2.0.0")
    write(
        root,
        "services/worker/chart/values.yaml",
        'image:\n  tag: ""\nsidecar:\n  image:\n    tag: ""\n',
    )

    # origin's main is this release. origin's develop moves the umbrella to
    # 5.1.7. The checkout is left on main, with the umbrella at 9.0.0.
    git(root, "init", "-q", "--initial-branch=main")
    # Test plumbing, kept out of the repository's history.
    write(
        root,
        ".git/info/exclude",
        "/bin/\n/Makefile\n/builder.sh\n/deploy/local-dev/\n/base.yaml\n",
    )
    git(root, "add", "-A")
    git(root, "commit", "-qm", "release")
    git(root, "init", "-q", "--bare", str(temp / "origin.git"))
    git(root, "remote", "add", "origin", str(temp / "origin.git"))
    git(root, "push", "-q", "origin", "main")
    git(root, "switch", "-q", "--create", "develop")
    set_umbrella_version(root, "5.1.7")
    git(root, "commit", "-qam", "develop: umbrella 5.1.7")
    git(root, "push", "-q", "origin", "develop")
    git(root, "switch", "-q", "main")


class MakeRun:
    def __init__(self, returncode, output, calls):
        self.returncode = returncode
        self.output = output
        self._calls = calls

    def calls(self, tool):
        return [call["args"] for call in self._calls if call["tool"] == tool]

    def chart_package_dirs(self):
        return [
            call["CHART_PACKAGE_DIR"]
            for call in self._calls
            if call["tool"] == "builder"
        ]


class MakefileTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="make template ")
        cls.addClassCleanup(temp.cleanup)
        cls.template = Path(temp.name)
        build_fixture(cls.template)

    def setUp(self):
        # The space in the folder name checks that the recipes quote paths.
        temp = tempfile.TemporaryDirectory(prefix="make chart ")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        shutil.copytree(self.template, self.temp, symlinks=True, dirs_exist_ok=True)
        self.root = self.temp / "work"
        # The copy still points at the template's origin.git.
        git(self.root, "remote", "set-url", "origin", str(self.temp / "origin.git"))
        self.log = self.temp / "calls.jsonl"

    def make(self, *args, env=None):
        run = self.run_make(args, env)
        self.assertEqual(
            run.returncode, 0, f"make {shlex.join(args)} failed:\n{run.output}"
        )
        return run

    def make_fails(self, *args, env=None):
        run = self.run_make(args, env)
        self.assertNotEqual(
            run.returncode,
            0,
            f"make {shlex.join(args)} succeeded:\n{run.output}, "
            + "when it should have failed",
        )
        return run

    def run_make(self, args, env):
        self.log.write_text("")
        result = subprocess.run(
            [
                "make",
                "--no-print-directory",
                # local.py from this checkout, run with this test's Python.
                f"PYTHON={sys.executable}",
                f"LOCAL_SCRIPT={LOCAL}",
                # Chart builds go to the fake builder; ci.py calls go to the fake ci.py.
                "BUILD_CHART=builder.sh",
                "CI_SCRIPT=bin/ci.py",
                *args,
            ],
            check=False,
            cwd=self.root,
            env={
                "PATH": str(self.root / "bin"),
                "HOME": str(self.temp),
                "TMPDIR": str(self.temp),
                "HELP_WIDTH": "80",
                "FAKE_TOOLS_LOG": str(self.log),
                **(env or {}),
            },
            # No terminal and no input, so the deploy prompt has no one to ask.
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
        )
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        # Checked here because the Makefile ignores some failures, such as kubectl's.
        unexpected = [call for call in calls if call.get("unexpected")]
        self.assertEqual(unexpected, [], result.stdout)
        return MakeRun(result.returncode, result.stdout, calls)


class ImageTargetTests(MakefileTest):
    WORKER = ("SERVICES=worker", "TAG=t1", "IMAGE_REGISTRY=localhost:5000")

    def test_build_runs_docker_build_for_each_image_of_the_service(self):
        run = self.make("build-helx-images", *self.WORKER)
        self.assertEqual(
            run.calls("docker"),
            [
                [
                    "build",
                    "--platform",
                    "linux/amd64",
                    "-f",
                    "services/worker/Dockerfile",
                    "-t",
                    "localhost:5000/worker:t1",
                    "services/worker",
                ],
                [
                    "build",
                    "--platform",
                    "linux/amd64",
                    "-f",
                    "services/worker/side car/Dockerfile",
                    "-t",
                    "localhost:5000/worker/sidecar:t1",
                    "services/worker/side car",
                ],
            ],
        )

    def test_build_with_services_all_builds_every_image_at_harbor(self):
        run = self.make("build-helx-images", "SERVICES=all", "TAG=t1")
        self.assertEqual(
            built_images(run.calls("docker")),
            [
                f"{HARBOR}/api:t1",
                f"{HARBOR}/worker:t1",
                f"{HARBOR}/worker/sidecar:t1",
            ],
        )

    def test_load_checks_each_image_exists_then_loads_it_into_kind(self):
        run = self.make("load-helx-images", *self.WORKER, "CLUSTER_NAME=dev")
        self.assertEqual(
            run.calls("docker"),
            [
                ["image", "inspect", "localhost:5000/worker:t1"],
                ["image", "inspect", "localhost:5000/worker/sidecar:t1"],
            ],
        )
        self.assertEqual(
            run.calls("kind"),
            [
                ["load", "docker-image", "localhost:5000/worker:t1", "--name", "dev"],
                [
                    "load",
                    "docker-image",
                    "localhost:5000/worker/sidecar:t1",
                    "--name",
                    "dev",
                ],
            ],
        )

    def test_push_checks_each_image_exists_then_pushes_it(self):
        run = self.make("push-helx-images", *self.WORKER)
        self.assertEqual(
            run.calls("docker"),
            [
                ["image", "inspect", "localhost:5000/worker:t1"],
                ["push", "localhost:5000/worker:t1"],
                ["image", "inspect", "localhost:5000/worker/sidecar:t1"],
                ["push", "localhost:5000/worker/sidecar:t1"],
            ],
        )

    def test_build_without_services_runs_no_docker(self):
        run = self.make_fails("build-helx-images")
        self.assertIn("SERVICES is required", run.output)
        self.assertEqual(run.calls("docker"), [])

    def test_push_with_all_and_other_names_runs_no_docker(self):
        run = self.make_fails("push-helx-images", "SERVICES=all worker")
        self.assertIn("remove the other names", run.output)
        self.assertEqual(run.calls("docker"), [])

    def test_failed_docker_build_stops_before_the_next_image(self):
        run = self.make_fails(
            "build-helx-images",
            "SERVICES=worker",
            "TAG=t1",
            env={"FAKE_DOCKER_EXIT": "1"},
        )
        # worker has two images; the second is never attempted.
        self.assertEqual(built_images(run.calls("docker")), [f"{HARBOR}/worker:t1"])

    def test_push_of_an_image_that_was_not_built_pushes_nothing(self):
        # docker image inspect fails, as it does for an image that does not exist.
        run = self.make_fails(
            "push-helx-images",
            "SERVICES=worker",
            "TAG=t1",
            env={"FAKE_DOCKER_EXIT": "1"},
        )
        self.assertIn(f"{HARBOR}/worker:t1 has not been built.", run.output)
        self.assertEqual(
            run.calls("docker"), [["image", "inspect", f"{HARBOR}/worker:t1"]]
        )


class ChartBuildTests(MakefileTest):
    PIN_WORKER = (
        "SERVICES=worker",
        "TAG=test-login",
        "IMAGE_REGISTRY=images.invalid/team",
        "CHART_DIST=custom dist",
    )
    # What the unreleased-image check prints about the local api chart.
    UNRELEASED_API = f"{HARBOR}/api:v1.1.0  (origin/main has appVersion 1.0.0)"

    def setUp(self):
        super().setUp()
        # The local api chart moves to 1.0.1, with an image (appVersion 1.1.0)
        # that origin/main has not released. A build that pins nothing still
        # uses the published api 1.0.0; pinning anything packages the local
        # api chart, so only then is api's image unreleased.
        set_chart(self.root, "api", "1.0.1", "1.1.0")

    def test_plain_build_packages_the_umbrella_with_chart_defaults(self):
        run = self.make("build-helx-chart")
        self.assertEqual(run.calls("builder"), [[UMBRELLA]])
        self.assertEqual(run.chart_package_dirs(), ["dist/charts"])
        self.assertNotIn(self.UNRELEASED_API, run.output)
        self.assertNotIn("warning: could not", run.output)

    def test_pinning_worker_passes_it_to_the_builder_and_warns_about_api(self):
        run = self.make("build-helx-chart", *self.PIN_WORKER)
        self.assertEqual(
            run.calls("builder"),
            [
                [
                    UMBRELLA,
                    "--local-images",
                    "test-login",
                    "worker",
                    "images.invalid/team",
                ],
            ],
        )
        self.assertEqual(run.chart_package_dirs(), ["custom dist"])
        self.assertIn(
            "Pinning worker to test-login at images.invalid/team; "
            "every other image keeps its chart defaults",
            run.output,
        )
        self.assertIn(self.UNRELEASED_API, run.output)
        self.assertNotIn("warning: could not", run.output)

    def test_services_all_pins_every_image_so_none_is_unreleased(self):
        run = self.make("build-helx-chart", "SERVICES=all", "TAG=develop-b27f1fa")
        self.assertEqual(
            run.calls("builder"),
            [
                [UMBRELLA, "--local-images", "develop-b27f1fa", "all"],
            ],
        )
        self.assertIn(
            "Pinning every image the umbrella depends on to develop-b27f1fa", run.output
        )
        self.assertNotIn(self.UNRELEASED_API, run.output)
        self.assertNotIn("warning: could not", run.output)

    def test_all_mixed_with_other_names_never_reaches_the_builder(self):
        run = self.make_fails("build-helx-chart", "SERVICES=all worker")
        self.assertIn("remove the other names", run.output)
        self.assertEqual(run.calls("builder"), [])

    def test_empty_tag_never_reaches_the_builder(self):
        run = self.make_fails("build-helx-chart", "SERVICES=worker", "TAG=")
        self.assertIn("TAG is empty", run.output)
        self.assertEqual(run.calls("builder"), [])

    def test_failed_build_skips_the_unreleased_image_check(self):
        run = self.make_fails(
            "build-helx-chart", *self.PIN_WORKER, env={"FAKE_BUILDER_EXIT": "1"}
        )
        # When the builder succeeds, this same build warns about api.
        self.assertNotIn(self.UNRELEASED_API, run.output)

    def test_a_failed_unreleased_image_check_only_warns(self):
        # origin cannot be reached, and no copy of origin/main is cached.
        git(self.root, "remote", "set-url", "origin", str(self.temp / "missing.git"))
        git(self.root, "update-ref", "-d", "refs/remotes/origin/main")
        run = self.make("build-helx-chart")
        self.assertIn("could not fetch origin main", run.output)
        self.assertIn(
            "could not check for unreleased images; the chart was still built",
            run.output,
        )


class DeployTests(MakefileTest):
    def test_ghcr_deploy_stops_when_origin_is_unreachable(self):
        git(self.root, "remote", "set-url", "origin", str(self.temp / "missing.git"))
        run = self.make_fails("helm-deploy-from-ghcr", "ASSUME_YES=1")
        self.assertIn("Cannot fetch origin develop", run.output)
        self.assertEqual(run.calls("helm"), [])

    def test_ghcr_deploy_passes_every_option_to_helm(self):
        # An exact CHART_VERSION needs no Git lookup, so no origin is needed.
        git(self.root, "remote", "remove", "origin")
        write(self.root, "my-list", "site settings.yaml\n")
        write(self.root, "site settings.yaml", "{}\n")
        run = self.make(
            "helm-deploy-from-ghcr",
            "CHART_VERSION=5.1.7",
            "CHART_REGISTRY=oci://charts.invalid/team",
            "RELEASE=my-release",
            "NAMESPACE=my-ns",
            "LOCAL_VALUES_FILE=my-list",
            "VALUES=a.yaml b.yaml",
            'HELM_FLAGS=--dry-run --set "note=a b"',
            "ASSUME_YES=1",
        )
        self.assertEqual(
            run.calls("helm"),
            [
                [
                    "upgrade",
                    "--install",
                    "my-release",
                    "oci://charts.invalid/team/helx",
                    "--version",
                    "5.1.7",
                    "--namespace",
                    "my-ns",
                    "--values",
                    "site settings.yaml",
                    "--values",
                    "a.yaml",
                    "--values",
                    "b.yaml",
                    "--dry-run",
                    "--set",
                    "note=a b",
                ]
            ],
        )
        # NAMESPACE is set, so kubectl is asked only for the context's name.
        self.assertEqual(run.calls("kubectl"), [["config", "current-context"]])
        self.assertIn("  values    site settings.yaml\n", run.output)
        self.assertIn("ASSUME_YES is set; continuing without asking.", run.output)
        self.assertIn(
            "make chart-registry-login CHART_REGISTRY=oci://charts.invalid/team",
            run.output,
        )

    def test_local_deploy_installs_the_archive_the_pointer_file_names(self):
        archive = "my packages/old release.tgz"
        write(self.root, archive)
        write(self.root, "my packages/.helx-chart.path", archive + "\n")
        # Valid values and no warnings, so a local deploy goes ahead without asking.
        run = self.make("helm-deploy-from-local", "CHART_DIST=my packages")
        self.assertEqual(
            run.calls("helm"),
            [
                [
                    "upgrade",
                    "--install",
                    "helx",
                    archive,
                    "--namespace",
                    "context-ns",
                    "--values",
                    "base.yaml",
                ]
            ],
        )

    def test_local_deploy_without_a_pointer_file_installs_nothing(self):
        # An archive alone is not enough: only the pointer file says which to install.
        write(self.root, "my packages/old release.tgz")
        run = self.make_fails("helm-deploy-from-local", "CHART_DIST=my packages")
        self.assertIn("No packaged umbrella chart", run.output)
        self.assertEqual(run.calls("helm"), [])

    def test_ghcr_deploy_without_a_terminal_or_assume_yes_installs_nothing(self):
        run = self.make_fails("helm-deploy-from-ghcr", "CHART_VERSION=5.1.7")
        self.assertIn("No terminal to ask on", run.output)
        self.assertEqual(run.calls("helm"), [])

    def test_deploy_without_any_namespace_installs_nothing(self):
        run = self.make_fails(
            "helm-deploy-from-ghcr",
            "CHART_VERSION=5.1.7",
            "ASSUME_YES=1",
            env={"FAKE_KUBECTL_NAMESPACE": ""},
        )
        self.assertIn("No namespace to deploy into", run.output)
        self.assertEqual(run.calls("helm"), [])


if __name__ == "__main__":
    unittest.main()
