from __future__ import annotations

import contextlib
from collections.abc import Iterator
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

@contextlib.contextmanager
def captured_stderr() -> Iterator[io.StringIO]:
    """Capture stderr so advisory warnings never reach the suite's own output.

    A warning printed by a test is indistinguishable from one CI should act on,
    so anything that deliberately triggers one captures it here instead.
    """
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        yield buffer


SCRIPT = Path(__file__).with_name("ci.py")
SPEC = importlib.util.spec_from_file_location("helx_ci", SCRIPT)
assert SPEC and SPEC.loader
ci = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = ci
SPEC.loader.exec_module(ci)

_GIT_ENVIRONMENT = patch.dict(os.environ)


def setUpModule() -> None:
    """Keep every git call inside the temporary repositories the tests create.

    Git runs hooks with GIT_DIR and similar variables pointing at the real
    repository, and every git process inherits them, including those ci.py
    starts. Under the pre-push hook, "git init" in a temporary directory then
    reinitialises the real repository as bare. Clear the variables git
    itself clears before running a command in another repository.
    """
    local_variables = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.split()
    _GIT_ENVIRONMENT.start()
    for name in local_variables:
        os.environ.pop(name, None)


def tearDownModule() -> None:
    _GIT_ENVIRONMENT.stop()


class TempTreeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write(self, relative: str, content: str = "") -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_chart(
        self,
        directory: str,
        *,
        name: str,
        version: str = "1.0.0",
        app_version: str | None = None,
        dependencies: str = "",
        chart_type: str | None = None,
    ) -> Path:
        app = f'appVersion: "{app_version}"\n' if app_version is not None else ""
        kind = f"type: {chart_type}\n" if chart_type is not None else ""
        return self.write(
            f"{directory}/Chart.yaml",
            f"apiVersion: v2\nname: {name}\nversion: {version}\n{kind}{app}{dependencies}",
        )


class GitFixtureTest(TempTreeTest):
    """Build a class's fixture repository once, then copy it into each test.

    Every git call is a process start, tens of milliseconds on macOS, so
    replaying the same history in every setUp dominated the suite. Subclasses
    build history in build_fixture and name the attributes it sets in
    fixture_attributes; commit hashes are identical in every copy.
    """

    fixture_attributes: tuple[str, ...] = ()
    _snapshot: tempfile.TemporaryDirectory | None = None
    _state: dict[str, Any] = {}

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._snapshot is not None:
            cls._snapshot.cleanup()
            cls._snapshot = None
        super().tearDownClass()

    def setUp(self) -> None:
        super().setUp()
        cls = type(self)
        if cls._snapshot is None:
            self.git("init", "-q")
            self.build_fixture()
            snapshot = tempfile.TemporaryDirectory()
            shutil.copytree(self.root, snapshot.name, symlinks=True, dirs_exist_ok=True)
            cls._snapshot = snapshot
            cls._state = {name: getattr(self, name) for name in self.fixture_attributes}
        else:
            shutil.copytree(cls._snapshot.name, self.root, symlinks=True, dirs_exist_ok=True)
            for name, value in cls._state.items():
                setattr(self, name, value)

    def build_fixture(self) -> None:
        raise NotImplementedError

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "user.email=ci@example.invalid", "-c", "user.name=ci", *args],
            cwd=self.root, text=True, capture_output=True, check=True,
        )

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", message)


class SemVerTests(unittest.TestCase):
    def test_numeric_semver_and_prerelease_ordering(self) -> None:
        self.assertLess(ci.SemVer.parse("1.2.3-rc.2"), ci.SemVer.parse("1.2.3"))
        self.assertLess(ci.SemVer.parse("1.2.3-rc.2"), ci.SemVer.parse("1.2.3-rc.10"))
        self.assertGreater(ci.SemVer.parse("2.0.0"), ci.SemVer.parse("1.99.99"))

    def test_requires_three_numeric_components(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "x.y.z"):
            ci.SemVer.parse("1.2")


class ConfigValidationTests(TempTreeTest):
    def test_exact_lock_and_local_dependency_metadata(self) -> None:
        self.write_chart("services/common/chart", name="common", version="1.2.3")
        parent = self.write_chart(
            "services/api/chart",
            name="api",
            dependencies=(
                "dependencies:\n"
                "  - name: common\n"
                "    version: 1.2.3\n"
                "    repository: file://../../common/chart\n"
            ),
        )
        lock = self.write(
            "services/api/chart/Chart.lock",
            "dependencies:\n"
            "  - name: common\n"
            "    version: 1.2.3\n"
            "    repository: file://../../common/chart\n",
        )
        self.assertEqual(ci.validate_chart(self.root, parent.parent)[0], "api")

        lock.write_text(lock.read_text().replace("1.2.3", "1.2.4"), encoding="utf-8")
        with self.assertRaisesRegex(ci.CIError, "tuples differ"):
            ci.exact_locked_dependencies(parent.parent)


    def test_full_validation_checks_image_definitions_and_unique_charts(self) -> None:
        self.write_chart("services/app/chart", name="app", app_version="2.0.0")
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart("deploy/helm/helx-chart", name="helx")
        for directory in (
            "services/app/chart",
            "deploy/helm/helx-common/chart",
            "deploy/helm/helx-chart",
        ):
            self.write(f"{directory}/.helmignore", "\n".join(ci.REQUIRED_HELMIGNORE) + "\n")
        images = []
        for index, name in enumerate(("app", "worker")):
            source = f"sources/{index}"
            self.write(f"{source}/Dockerfile", "FROM scratch\n")
            self.write(f"{source}/chart-only/keep", "")
            images.append(
                {
                    "name": name,
                    "component": "app",
                    "chart": "services/app/chart",
                    "repository": f"repo/{index}",
                    "context": source,
                    "dockerfile": f"{source}/Dockerfile",
                    "sources": [source],
                    "excludes": [f"{source}/chart-only"],
                }
            )
        config = self.write(
            ".github/ci/images.yaml",
            json.dumps({"registry": ci.REGISTRY, "images": images}),
        )
        charts = ci.validate_config(self.root, config)
        self.assertEqual(set(charts), {"app", "helx-common", "helx"})

        self.write_chart("services/duplicate/chart", name="app")
        with self.assertRaisesRegex(ci.CIError, "duplicated"):
            ci.validate_config(self.root, config)

    def test_tag_path_must_be_declared_in_the_chart_values(self) -> None:
        self.write_chart("services/app/chart", name="app", app_version="2.0.0")
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart("deploy/helm/helx-chart", name="helx")
        self.write(
            "services/app/chart/values.yaml",
            "controller:\n  image:\n    repository: example/app\n    tag: latest\n",
        )
        self.write("sources/Dockerfile", "FROM scratch\n")
        image = {
            "name": "app",
            "component": "app",
            "chart": "services/app/chart",
            "repository": "app",
            "context": "sources",
            "dockerfile": "sources/Dockerfile",
            "sources": ["sources"],
            "excludes": [],
        }
        good = self.write(
            "good.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [dict(image, tag_path="controller.image.tag")],
                }
            ),
        )
        self.assertEqual(len(ci.validate_images(self.root, good)["images"]), 1)

        bad = self.write(
            "bad.yaml",
            json.dumps({"registry": ci.REGISTRY, "images": [dict(image, tag_path="image.tag")]}),
        )
        with self.assertRaisesRegex(ci.CIError, r"tag_path 'image.tag' is not declared"):
            ci.validate_images(self.root, bad)

    def test_service_defaults_and_variants_expand_to_normalized_images(self) -> None:
        images = ci.expand_service_images(
            {
                "appstore": {},
                "appstore-prepuller": {
                    "context": "controller",
                    "dockerfile": "controller/Dockerfile",
                },
                "appstore-sockets": {
                    "images": {
                        "server": {},
                        "monitoring": {
                            "context": "monitoring",
                            "dockerfile": "monitoring/Dockerfile",
                        },
                    }
                },
                "ldap-sync": {},
                "ui": {"repository": "helx-ui"},
            }
        )
        by_name = {image["name"]: image for image in images}
        self.assertEqual(
            set(by_name),
            {
                "appstore",
                "appstore-prepuller",
                "appstore-sockets-server",
                "appstore-sockets-monitoring",
                "ldap-sync",
                "ui",
            },
        )

        self.assertEqual(by_name["ldap-sync"]["component"], "ldap-sync")
        self.assertEqual(by_name["ldap-sync"]["chart"], "services/ldap-sync/chart")
        self.assertEqual(by_name["ldap-sync"]["context"], "services/ldap-sync")
        self.assertEqual(by_name["ldap-sync"]["dockerfile"], "services/ldap-sync/Dockerfile")
        self.assertEqual(by_name["ldap-sync"]["sources"], ["services/ldap-sync"])
        self.assertEqual(by_name["ldap-sync"]["excludes"], ["services/ldap-sync/chart"])
        self.assertEqual(
            by_name["appstore-prepuller"]["context"],
            "services/appstore-prepuller/controller",
        )
        self.assertEqual(
            by_name["appstore-sockets-monitoring"]["repository"],
            "appstore-sockets/monitoring",
        )
        self.assertEqual(
            by_name["appstore-sockets-server"]["dockerfile"],
            "services/appstore-sockets/Dockerfile",
        )
        self.assertEqual(by_name["ui"]["repository"], "helx-ui")


class ImageMatrixTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.write_chart("services/api/chart", name="api", app_version="3.4.5")
        self.config = self.write(
            "images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": "api",
                            "component": "api",
                            "chart": "services/api/chart",
                            "repository": "api",
                            "context": "services/api",
                            "dockerfile": "services/api/Dockerfile",
                            "sources": ["services/api"],
                            "excludes": ["services/api/chart"],
                        },
                        {
                            "name": "worker",
                            "component": "api",
                            "chart": "services/api/chart",
                            "repository": "api/worker",
                            "context": "services/api/worker",
                            "dockerfile": "services/api/worker/Dockerfile",
                            "sources": ["services/api/worker"],
                            "excludes": [],
                        },
                    ],
                }
            ),
        )

    def test_base_selects_sources_but_excludes_chart_paths(self) -> None:
        with patch.object(ci, "changed_paths", return_value=["services/api/chart/values.yaml"]):
            self.assertEqual(ci.image_matrix(self.root, base="base", config_path=self.config), [])

        with patch.object(ci, "changed_paths", return_value=["services/api/worker/job.py"]):
            matrix = ci.image_matrix(self.root, base="base", config_path=self.config)
        self.assertEqual([item["name"] for item in matrix], ["api", "worker"])
        self.assertEqual(
            [item["job_name"] for item in matrix],
            ["Build api image", "Build worker image"],
        )
        self.assertEqual({item["tag"] for item in matrix}, {"v3.4.5"})

    def test_shared_build_changes_select_every_image(self) -> None:
        with patch.object(
            ci, "changed_paths", return_value=[".github/actions/build-service/action.yml"]
        ):
            matrix = ci.image_matrix(self.root, base="base", config_path=self.config)
        self.assertEqual([item["name"] for item in matrix], ["api", "worker"])

    def test_empty_matrix_sentinel_has_blank_required_fields(self) -> None:
        sentinel = ci.empty_image()
        self.assertEqual(sentinel["name"], "none changed")
        self.assertEqual(sentinel["job_name"], "No images to build")
        self.assertEqual(sentinel["repository"], "")
        self.assertEqual(sentinel["tag"], "")


class ReleaseGateTests(unittest.TestCase):
    def test_release_requires_increase_unless_forced(self) -> None:
        self.assertTrue(ci.release_decision("4.5.7", "4.5.6"))
        self.assertFalse(ci.release_decision("4.5.6", "4.5.6"))
        self.assertTrue(ci.release_decision("4.5.6", "4.5.6", force=True))
        self.assertFalse(ci.release_decision("4.5.6", None))
        self.assertTrue(ci.release_decision("4.5.6", None, force=True))
        with self.assertRaisesRegex(ci.CIError, "regressed"):
            ci.release_decision("4.5.5", "4.5.6")


class ManifestTests(TempTreeTest):
    def chart_archive(self, relative: str, chart_yaml: str) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = chart_yaml.encode()
        info = tarfile.TarInfo("appstore/Chart.yaml")
        info.size = len(payload)
        info.mtime = 0
        with tarfile.open(path, "w:gz") as archive:
            archive.addfile(info, io.BytesIO(payload))
        return path

    def test_manifest_uses_locked_archive_metadata_and_mocked_digest(self) -> None:
        dependency = (
            "dependencies:\n"
            "  - name: appstore\n"
            "    version: 5.1.4\n"
            "    repository: oci://example.test/charts\n"
        )
        self.write_chart(
            "deploy/helm/helx-chart", name="helx", version="4.5.7", dependencies=dependency
        )
        digest = "sha256:" + "a" * 64
        self.write(
            "deploy/helm/helx-chart/Chart.lock",
            dependency + f"digest: {digest}\n",
        )
        self.chart_archive(
            "deploy/helm/helx-chart/charts/appstore-5.1.4.tgz",
            "apiVersion: v2\nname: appstore\nversion: 5.1.4\nappVersion: 4.4.1\n",
        )
        config = self.write(
            "images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": "appstore",
                            "component": "appstore",
                            "chart": "unused",
                            "repository": "appstore",
                            "context": "unused",
                            "dockerfile": "unused",
                            "sources": [],
                            "excludes": [],
                        },
                        {
                            "name": "not-in-umbrella",
                            "component": "other",
                            "chart": "unused",
                            "repository": "other",
                            "context": "unused",
                            "dockerfile": "unused",
                            "sources": [],
                            "excludes": [],
                        },
                    ],
                }
            ),
        )
        image_digest = "sha256:" + "b" * 64
        with patch.object(ci, "inspect_digest", return_value=image_digest) as inspect:
            manifest = ci.build_release_manifest(self.root, "commit-sha", config)

        self.assertEqual(manifest["release"]["tag"], "v4.5.7")
        self.assertEqual(manifest["umbrella"]["lock_digest"], digest)
        self.assertEqual([item["name"] for item in manifest["dependencies"]], ["appstore"])
        self.assertEqual(manifest["release"]["commit"], "commit-sha")
        image = manifest["dependencies"][0]["images"][0]
        self.assertEqual(
            image,
            {
                "name": "appstore",
                "tag": "v4.4.1",
                "reference": f"{ci.REGISTRY}/appstore:v4.4.1",
                "digest": image_digest,
                "immutable_reference": f"{ci.REGISTRY}/appstore@{image_digest}",
            },
        )
        inspect.assert_called_once_with(f"{ci.REGISTRY}/appstore:v4.4.1")
        self.assertNotIn("not-in-umbrella", json.dumps(manifest))

        notes = ci.release_notes(manifest)
        self.assertIn("# HeLx release v4.5.7", notes)
        self.assertIn("- Commit: `commit-sha`", notes)
        self.assertIn(f"- Helm lock digest: `{digest}`", notes)
        self.assertIn(f"`{ci.REGISTRY}/appstore:v4.4.1` (`{image_digest}`)", notes)


class CandidateChannelTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.5.6",
            app_version="3.6.4",
            dependencies=(
                "dependencies:\n"
                "  - name: appstore\n"
                "    version: 5.1.4\n"
                "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
                "  - name: sockets\n"
                "    version: 2.1.0\n"
                "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
            ),
        )
        self.write(
            "deploy/helm/helx-chart/Chart.lock",
            "dependencies:\n"
            "  - name: appstore\n"
            "    version: 5.1.4\n"
            "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
            "  - name: sockets\n"
            "    version: 2.1.0\n"
            "    repository: oci://ghcr.io/helxplatform/helm-charts\n",
        )
        self.write_chart("services/appstore/chart", name="appstore", app_version="3.6.4")
        self.write_chart("services/sockets/chart", name="sockets", app_version="2.1.0")
        self.write_chart("services/loose/chart", name="loose", app_version="1.0.0")
        self.write(
            str(ci.IMAGES_FILE),
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": "appstore",
                            "component": "appstore",
                            "chart": "services/appstore/chart",
                            "repository": "appstore",
                            "context": "services/appstore",
                            "dockerfile": "services/appstore/Dockerfile",
                            "sources": ["services/appstore"],
                            "excludes": [],
                        },
                        {
                            "name": "sockets-monitoring",
                            "component": "sockets",
                            "chart": "services/sockets/chart",
                            "repository": "sockets/monitoring",
                            "context": "services/sockets/monitoring",
                            "dockerfile": "services/sockets/monitoring/Dockerfile",
                            "sources": ["services/sockets/monitoring"],
                            "excludes": [],
                            "tag_path": "monitoring.image.tag",
                        },
                        {
                            # Not an umbrella dependency, so it earns no override.
                            "name": "loose",
                            "component": "loose",
                            "chart": "services/loose/chart",
                            "repository": "loose",
                            "context": "services/loose",
                            "dockerfile": "services/loose/Dockerfile",
                            "sources": ["services/loose"],
                            "excludes": [],
                        },
                    ],
                }
            ),
        )

    def run_cli(self, *argv: str) -> int:
        with patch.object(ci, "ROOT", self.root):
            return ci.main(argv)

    def github_outputs(self, *argv: str) -> dict[str, str]:
        path = self.write("github-output")
        self.assertEqual(self.run_cli(*argv, "--github-output", str(path)), 0)
        return dict(line.split("=", 1) for line in path.read_text().splitlines())

    def test_candidate_version_defaults_to_develop_and_prints_a_prerelease(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(self.run_cli("candidate-version"), 0)
        candidate = output.getvalue().strip()
        self.assertEqual(candidate, "4.5.6-develop")
        self.assertLess(ci.SemVer.parse(candidate), ci.SemVer.parse("4.5.6"))

    def test_candidate_version_outputs_for_each_build_kind(self) -> None:
        for kind in ("local", "develop"):
            with self.subTest(kind=kind):
                self.assertEqual(
                    self.github_outputs("candidate-version", "--kind", kind),
                    {"base-version": "4.5.6", "version": f"4.5.6-{kind}"},
                )

    def test_candidate_version_rejects_prerelease_input_and_arbitrary_kinds(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "prerelease"):
            ci.candidate_version("4.5.6-develop")
        with captured_stderr(), self.assertRaises(SystemExit):
            self.run_cli("candidate-version", "--kind", "qa")

    def test_deep_merge_keeps_unrelated_existing_values(self) -> None:
        base = {"global": {"keep": True}, "appstore": {"replicas": 2}}
        merged = ci.deep_merge(base, {"appstore": {"image": {"tag": "develop-abc1234"}}})
        self.assertIsNot(merged, base)
        self.assertEqual(base, {"global": {"keep": True}, "appstore": {"replicas": 2}})
        self.assertEqual(merged["global"], {"keep": True})
        self.assertEqual(merged["appstore"], {"replicas": 2, "image": {"tag": "develop-abc1234"}})

    def test_develop_tag_flows_from_every_planned_image_to_only_locked_images(self) -> None:
        outputs = self.github_outputs(
            "image-matrix", "--all", "--develop-commit", "e3452604aaaabbbbccccddddeeeeffff00001111"
        )
        tag = outputs["image-tag"]
        self.assertEqual(tag, "develop-e345260")
        matrix = json.loads(outputs["matrix"])
        self.assertEqual(
            {entry["name"]: entry["tag"] for entry in matrix},
            {"appstore": tag, "sockets-monitoring": tag, "loose": tag},
        )
        self.assertEqual(self.run_cli("candidate-values", "--tag", tag, "--output", "pins.yaml"), 0)
        self.assertEqual(
            ci.read_yaml(self.root / "pins.yaml"),
            {
                "appstore": {"image": {"tag": tag}},
                "sockets": {"monitoring": {"image": {"tag": tag}}},
            },
        )

    def test_matrix_without_develop_commit_has_only_per_chart_tags(self) -> None:
        outputs = self.github_outputs("image-matrix", "--all")
        self.assertEqual(set(outputs), {"matrix"})
        self.assertEqual(
            {entry["name"]: entry["tag"] for entry in json.loads(outputs["matrix"])},
            {"appstore": "v3.6.4", "sockets-monitoring": "v2.1.0", "loose": "v1.0.0"},
        )

    def test_develop_matrix_rejects_bad_shas_without_writing_outputs(self) -> None:
        path = self.root / "github-output"
        for sha in ("", "abc123", "DEADBEE", "not-a-sha", "0" * 41):
            with self.subTest(sha=sha), captured_stderr() as error:
                status = self.run_cli(
                    "image-matrix", "--all", "--develop-commit", sha, "--github-output", str(path)
                )
                self.assertNotEqual(status, 0)
                self.assertIn("hexadecimal", error.getvalue())
                self.assertFalse(path.exists())

    def test_develop_tag_does_not_bypass_app_version_validation(self) -> None:
        self.write_chart("services/loose/chart", name="loose", app_version="invalid")
        with captured_stderr() as error:
            status = self.run_cli(
                "image-matrix", "--all", "--develop-commit", "b27f1fa", "--github-output", "outputs"
            )
        self.assertNotEqual(status, 0)
        self.assertIn("loose appVersion", error.getvalue())
        self.assertFalse((self.root / "outputs").exists())

    def test_selective_merge_preserves_unrelated_values(self) -> None:
        path = self.write("values.yaml", "appstore: {replicas: 2}\nsockets: {enabled: false}\n")
        status = self.run_cli(
            "candidate-values", "--services", "appstore", "--tag", "test-login",
            "--registry", "localhost:5000", "--merge-into", str(path),
        )
        self.assertEqual(status, 0)
        self.assertEqual(ci.read_yaml(path), {
            "appstore": {
                "replicas": 2,
                "image": {"tag": "test-login", "repository": "localhost:5000/appstore"},
            },
            "sockets": {"enabled": False},
        })

    def test_an_explicitly_selected_off_lock_service_is_rejected(self) -> None:
        with captured_stderr() as error:
            status = self.run_cli(
                "candidate-values", "--tag", "test-login", "--services", "appstore loose",
                "--output", "pins.yaml",
            )
        self.assertNotEqual(status, 0)
        self.assertIn("Not an umbrella dependency", error.getvalue())
        self.assertIn("loose", error.getvalue())
        self.assertFalse((self.root / "pins.yaml").exists())

    def test_candidate_values_requires_a_tag(self) -> None:
        with captured_stderr() as error, self.assertRaises(SystemExit):
            self.run_cli("candidate-values", "--output", "pins.yaml")
        self.assertIn("--tag", error.getvalue())


class LockDigestTests(unittest.TestCase):
    # Oracle: this dependency set and digest were produced by helm itself and
    # committed as deploy/helm/helx-chart/Chart.lock, so the assertion pins the
    # exact field order and omitempty behaviour of Helm's resolver.HashReq.
    REGISTRY = "oci://ghcr.io/helxplatform/helm-charts"
    PINS = (
        ("appstore", "5.1.4", REGISTRY),
        ("appstore-sockets", "2.1.0", REGISTRY),
        ("backup-pvc-cronjob", "0.2.1", REGISTRY),
        ("helx-ldap", "0.1.2", "file://../../../services/helx-ldap/chart"),
        ("image-utils", "1.0.0", REGISTRY),
        ("nfs-server", "0.2.5", REGISTRY),
        ("nfsrods", "2.0.4", REGISTRY),
        ("pod-reaper", "0.2.5", REGISTRY),
        ("resty", "1.0.5", REGISTRY),
        ("search", "7.0.0", REGISTRY),
        ("ui", "1.6.0", REGISTRY),
    )
    DIGEST = "sha256:f04ca543ec1ae416e77b6940cfd48b08331173f23fb2e02fcfe8f3c268b54fba"

    def test_reproduces_a_helm_generated_digest(self) -> None:
        chart = {
            "dependencies": [
                {
                    "name": name,
                    "condition": f"{name}.enabled",
                    "version": version,
                    "repository": repository,
                }
                for name, version, repository in self.PINS
            ]
        }
        locked = [ci.Dependency(n, v, r) for n, v, r in self.PINS]
        self.assertEqual(ci.lock_digest(chart, locked), self.DIGEST)

    def test_digest_changes_when_a_pin_changes(self) -> None:
        chart = {"dependencies": [{"name": "api", "version": "1.0.0", "repository": "oci://x/y"}]}
        locked = [ci.Dependency("api", "1.0.0", "oci://x/y")]
        bumped = [ci.Dependency("api", "1.0.1", "oci://x/y")]
        self.assertNotEqual(ci.lock_digest(chart, locked), ci.lock_digest(chart, bumped))


class DependencyVersionInvariantTests(TempTreeTest):
    REGISTRY = "oci://ghcr.io/helxplatform/helm-charts"

    def build(self, pin: str, tree: str, repository: str | None = None) -> None:
        self.write_chart("services/api/chart", name="api", version=tree, app_version="1.0.0")
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.6.0",
            dependencies=(
                "dependencies:\n"
                "  - name: api\n"
                f"    version: {pin}\n"
                f"    repository: {repository or self.REGISTRY}\n"
            ),
        )

    def test_equal_versions_are_accepted(self) -> None:
        self.build("1.2.3", "1.2.3")
        ci.validate_dependency_versions(self.root)

    def test_tree_ahead_of_the_pin_is_rejected(self) -> None:
        self.build("1.2.3", "1.2.4")
        with self.assertRaisesRegex(ci.CIError, r"pins 'api' '1.2.3'.*is '1.2.4'"):
            ci.validate_dependency_versions(self.root)

    def test_tree_behind_the_pin_is_rejected(self) -> None:
        self.build("1.2.4", "1.2.3")
        with self.assertRaisesRegex(ci.CIError, r"pins 'api' '1.2.4'.*is '1.2.3'"):
            ci.validate_dependency_versions(self.root)

    def test_file_dependencies_are_left_to_validate_chart(self) -> None:
        self.build("1.2.3", "1.2.4", repository="file://../../../services/api/chart")
        ci.validate_dependency_versions(self.root)

    def test_library_charts_may_be_pinned_to_another_version(self) -> None:
        """A library ships templates, so a consumer adopts a new one when ready."""
        self.write_chart(
            "deploy/helm/helx-common/chart",
            name="helx-common",
            version="0.2.0",
            chart_type="library",
        )
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.6.0",
            dependencies=(
                "dependencies:\n"
                "  - name: helx-common\n"
                "    version: 0.1.0\n"
                f"    repository: {self.REGISTRY}\n"
            ),
        )
        ci.validate_dependency_versions(self.root)


    def test_dependency_absent_from_the_tree_is_ignored(self) -> None:
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.6.0",
            dependencies=(
                "dependencies:\n"
                "  - name: external\n"
                "    version: 9.9.9\n"
                f"    repository: {self.REGISTRY}\n"
            ),
        )
        ci.validate_dependency_versions(self.root)


class LockSyncTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.chart_dir = self.root / "deploy/helm/helx-chart"
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.6.0",
            dependencies=(
                "dependencies:\n"
                "  - name: api\n"
                "    version: 1.2.3\n"
                "    repository: oci://example.invalid/charts\n"
            ),
        )

    def write_lock(self) -> None:
        (self.chart_dir / "Chart.lock").write_text(
            ci.render_lock(self.chart_dir), encoding="utf-8"
        )

    def test_rendered_lock_satisfies_the_exactness_check(self) -> None:
        self.write_lock()
        self.assertTrue(ci.lock_matches_chart(self.chart_dir))
        locked = ci.exact_locked_dependencies(self.chart_dir)
        self.assertEqual([(item.name, item.version) for item in locked], [("api", "1.2.3")])

    def test_missing_lock_does_not_match(self) -> None:
        self.assertFalse(ci.lock_matches_chart(self.chart_dir))

    def test_lock_goes_stale_when_a_pin_moves(self) -> None:
        self.write_lock()
        chart = self.chart_dir / "Chart.yaml"
        chart.write_text(chart.read_text().replace("1.2.3", "1.2.4"), encoding="utf-8")
        self.assertFalse(ci.lock_matches_chart(self.chart_dir))

    def test_sync_replaces_a_conflicted_lock(self) -> None:
        self.write(
            "deploy/helm/helx-chart/Chart.lock",
            "<<<<<<< HEAD\ninvalid lock\n=======\nother invalid lock\n>>>>>>> develop\n",
        )
        self.assertFalse(ci.lock_matches_chart(self.chart_dir))

        with patch.object(ci, "ROOT", self.root), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(ci.main(["sync-lock", "deploy/helm/helx-chart"]), 0)

        self.assertTrue(ci.lock_matches_chart(self.chart_dir))


BASELINE_HELMIGNORE = "\n".join(ci.REQUIRED_HELMIGNORE) + "\n"


class HelmIgnoreTests(TempTreeTest):
    def rules(self, body: str) -> Path:
        self.write_chart("services/api/chart", name="api")
        return self.write("services/api/chart/.helmignore", body)

    def test_bare_pattern_matches_a_base_name_at_any_depth(self) -> None:
        chart = self.rules(".gitignore\n").parent
        self.assertTrue(ci.helm_ignores(chart, ".gitignore"))
        self.assertTrue(ci.helm_ignores(chart, "templates/.gitignore"))
        self.assertFalse(ci.helm_ignores(chart, "Chart.yaml"))

    def test_glob_matches_by_base_name(self) -> None:
        chart = self.rules("*.swp\n").parent
        self.assertTrue(ci.helm_ignores(chart, "templates/deployment.yaml.swp"))
        self.assertFalse(ci.helm_ignores(chart, "templates/deployment.yaml"))

    def test_pattern_with_a_slash_is_anchored(self) -> None:
        chart = self.rules("charts/*/README.md\n").parent
        self.assertTrue(ci.helm_ignores(chart, "charts/sub/README.md"))
        self.assertFalse(ci.helm_ignores(chart, "README.md"))

    def test_directory_rule_excludes_the_whole_subtree(self) -> None:
        chart = self.rules(".git/\n").parent
        self.assertTrue(ci.helm_ignores(chart, ".git/config"))
        # A directory-only rule must not match a file of the same name.
        self.assertFalse(ci.helm_ignores(chart, ".git"))

    def test_negation_wins_when_it_is_matched_first(self) -> None:
        chart = self.rules("!README.md\nREADME.md\n").parent
        self.assertFalse(ci.helm_ignores(chart, "README.md"))

    def test_comments_and_blank_lines_are_skipped(self) -> None:
        chart = self.rules("# a comment\n\n.gitignore\n").parent
        self.assertEqual(len(ci.helmignore_rules(chart)), 1)

    def test_absent_helmignore_ignores_nothing(self) -> None:
        self.write_chart("services/api/chart", name="api")
        self.assertFalse(ci.helm_ignores(self.root / "services/api/chart", ".gitignore"))


class PackagedChangeTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.write_chart("services/api/chart", name="api")
        self.write("services/api/chart/.helmignore", BASELINE_HELMIGNORE)
        self.chart_dir = self.root / "services/api/chart"

    def test_ignored_file_does_not_gate(self) -> None:
        self.assertFalse(
            ci.packaged_change(self.root, self.chart_dir, ["services/api/chart/.gitignore"])
        )

    def test_packaged_file_gates(self) -> None:
        for path in ("Chart.yaml", "Chart.lock", "values.yaml", "templates/deployment.yaml"):
            with self.subTest(path=path):
                self.assertTrue(
                    ci.packaged_change(self.root, self.chart_dir, [f"services/api/chart/{path}"])
                )

    def test_paths_outside_the_chart_do_not_gate(self) -> None:
        self.assertFalse(ci.packaged_change(self.root, self.chart_dir, [".github/workflows/ci.yml"]))


class HelmIgnoreValidationTests(TempTreeTest):
    def build(self, body: str | None) -> None:
        self.write_chart("services/api/chart", name="api")
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart("deploy/helm/helx-chart", name="helx")
        for directory in ("services/api/chart", "deploy/helm/helx-common/chart", "deploy/helm/helx-chart"):
            if body is not None:
                self.write(f"{directory}/.helmignore", body)

    def test_compliant_charts_pass(self) -> None:
        self.build(BASELINE_HELMIGNORE)
        ci.validate_helmignore(self.root)

    def test_missing_file_is_reported(self) -> None:
        self.build(None)
        with self.assertRaisesRegex(ci.CIError, "has no .helmignore"):
            ci.validate_helmignore(self.root)

    def test_missing_baseline_pattern_is_reported(self) -> None:
        self.build(BASELINE_HELMIGNORE.replace(".gitignore\n", ""))
        with self.assertRaisesRegex(ci.CIError, r"missing: \.gitignore"):
            ci.validate_helmignore(self.root)

    def test_excluding_an_essential_path_is_reported(self) -> None:
        self.build(BASELINE_HELMIGNORE + "templates/\n")
        with self.assertRaisesRegex(ci.CIError, "which every chart must package"):
            ci.validate_helmignore(self.root)


class DockerIgnoreTests(TempTreeTest):
    def context(self, body: str) -> Path:
        self.write("services/api/.dockerignore", body)
        return self.root / "services/api"

    def test_patterns_are_anchored_to_the_context_root(self) -> None:
        context = self.context("*.log\n")
        self.assertTrue(ci.docker_ignores(context, "build.log"))
        # Docker's match does not cross a path separator.
        self.assertFalse(ci.docker_ignores(context, "sub/build.log"))

    def test_directory_excludes_its_subtree(self) -> None:
        context = self.context("chart/\n")
        self.assertTrue(ci.docker_ignores(context, "chart/Chart.yaml"))
        self.assertFalse(ci.docker_ignores(context, "charts/Chart.yaml"))

    def test_absent_file_excludes_nothing(self) -> None:
        self.assertFalse(ci.docker_ignores(self.root / "services/api", "anything"))

    def test_image_gate_skips_paths_docker_never_receives(self) -> None:
        self.write_chart("services/api/chart", name="api", app_version="1.0.0")
        self.write("services/api/Dockerfile", "FROM scratch\n")
        self.context("README.md\n")
        image = {
            "name": "api",
            "component": "api",
            "chart": "services/api/chart",
            "repository": "api",
            "context": "services/api",
            "dockerfile": "services/api/Dockerfile",
            "sources": ["services/api"],
            "excludes": [],
        }
        self.assertFalse(ci.image_source_changed(image, ["services/api/README.md"], self.root))
        self.assertTrue(ci.image_source_changed(image, ["services/api/main.go"], self.root))
        # Without a root there is no context to consult, so nothing is filtered.
        self.assertTrue(ci.image_source_changed(image, ["services/api/README.md"]))

    def test_unsupported_syntax_is_rejected(self) -> None:
        self.write_chart("services/api/chart", name="api", app_version="1.0.0")
        self.write("services/api/Dockerfile", "FROM scratch\n")
        config = self.write(
            "images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": "api",
                            "component": "api",
                            "chart": "services/api/chart",
                            "repository": "api",
                            "context": "services/api",
                            "dockerfile": "services/api/Dockerfile",
                            "sources": ["services/api"],
                            "excludes": [],
                        }
                    ],
                }
            ),
        )
        for pattern in ("!keep.me", "build/**"):
            with self.subTest(pattern=pattern):
                self.context(pattern + "\n")
                with self.assertRaisesRegex(ci.CIError, re.escape(f"uses {pattern!r}")):
                    ci.validate_dockerignore(self.root, config)


class UntrackedChangeTests(GitFixtureTest):
    """A local run must be able to see what CI will see once files are committed."""

    fixture_attributes = ("base",)

    def build_fixture(self) -> None:
        self.write_chart("services/api/chart", name="api", version="1.0.0")
        self.commit("base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def test_untracked_file_is_invisible_by_default(self) -> None:
        # The exact shape of the bug: a newly created .helmignore is packaged, so
        # it changes the chart, but base..HEAD cannot see it until it is committed.
        self.write("services/api/chart/.helmignore", ".gitignore\n")
        self.assertEqual(ci.changed_paths(self.root, self.base), [])
        self.assertEqual(
            ci.changed_paths(self.root, self.base, include_untracked=True),
            ["services/api/chart/.helmignore"],
        )

    def test_uncommitted_modification_is_invisible_by_default(self) -> None:
        chart = self.root / "services/api/chart/Chart.yaml"
        chart.write_text(chart.read_text() + "description: edited\n", encoding="utf-8")
        self.assertEqual(ci.changed_paths(self.root, self.base), [])
        self.assertEqual(
            ci.changed_paths(self.root, self.base, include_untracked=True),
            ["services/api/chart/Chart.yaml"],
        )

    def test_gitignored_files_stay_out_of_both_modes(self) -> None:
        self.write(".gitignore", "ignored/\n")
        self.write("ignored/junk.txt", "junk")
        for include_untracked in (False, True):
            with self.subTest(include_untracked=include_untracked):
                self.assertNotIn(
                    "ignored/junk.txt",
                    ci.changed_paths(self.root, self.base, include_untracked=include_untracked),
                )

    def test_version_gate_explains_an_unidentified_version_convergence(self) -> None:
        self.git("branch", "develop", self.base)
        self.write("services/api/chart/.helmignore", ".gitignore\n")
        empty = {"registry": ci.REGISTRY, "images": []}
        with patch.object(ci, "load_images_config", return_value=empty):
            # Committed history alone shows nothing to gate on.
            ci.check_versions(self.root, "develop")
            with self.assertRaises(ci.CIError) as raised:
                ci.check_versions(self.root, "develop", include_untracked=True, release_ref="develop")

        self.assertEqual(
            str(raised.exception),
            "Version checks failed:\n"
            "- We were unable to identify what caused the convergence, but the develop "
            "branch and your branch now have the same version for the api service chart. "
            "Therefore the services/api/chart chart version must increase above '1.0.0'; "
            "current value is '1.0.0'.",
        )

    def test_version_gate_names_the_base_commit_that_introduced_the_version(self) -> None:
        chart = self.root / "services/api/chart/Chart.yaml"
        chart.write_text(chart.read_text().replace("version: 1.0.0", "version: 1.0.1"), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "Bump api chart version")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("branch", "develop", self.base)
        self.write("services/api/chart/templates/deployment.yaml", "apiVersion: v1\nkind: ConfigMap\n")

        empty = {"registry": ci.REGISTRY, "images": []}
        with (
            patch.object(ci, "load_images_config", return_value=empty),
            self.assertRaises(ci.CIError) as raised,
        ):
            ci.check_versions(self.root, "develop", include_untracked=True, release_ref="develop")

        self.assertEqual(
            str(raised.exception),
            "Version checks failed:\n"
            "- The services/api/chart chart version must increase above '1.0.1'; "
            "current value is '1.0.1'. The develop branch introduced '1.0.1' in "
            f"{self.base[:12]} ('Bump api chart version'); your branch also changes files "
            "in the packaged chart, so choose a newer version.",
        )

    def test_version_gate_does_not_call_a_regression_convergence(self) -> None:
        chart = self.root / "services/api/chart/Chart.yaml"
        chart.write_text(chart.read_text().replace("version: 1.0.0", "version: 1.0.1"), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "Bump api chart version")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.git("branch", "develop", self.base)
        chart.write_text(chart.read_text().replace("version: 1.0.1", "version: 1.0.0"), encoding="utf-8")

        empty = {"registry": ci.REGISTRY, "images": []}
        with (
            patch.object(ci, "load_images_config", return_value=empty),
            self.assertRaises(ci.CIError) as raised,
        ):
            ci.check_versions(self.root, "develop", include_untracked=True, release_ref="develop")

        message = str(raised.exception)
        self.assertIn("services/api/chart chart version must not decrease below '1.0.1'", message)
        self.assertNotIn("convergence", message)


class LocalServiceBuildTests(TempTreeTest):
    """A developer rebuilding one service should pin only that service."""

    def setUp(self) -> None:
        super().setUp()
        self.write_chart(
            "deploy/helm/helx-chart",
            name="helx",
            version="4.6.1",
            dependencies=(
                "dependencies:\n"
                "  - name: api\n"
                "    version: 1.0.0\n"
                "    repository: oci://example.invalid/charts\n"
                "  - name: worker\n"
                "    version: 2.0.0\n"
                "    repository: oci://example.invalid/charts\n"
            ),
        )
        self.write(
            "deploy/helm/helx-chart/Chart.lock",
            "dependencies:\n"
            "  - name: api\n"
            "    version: 1.0.0\n"
            "    repository: oci://example.invalid/charts\n"
            "  - name: worker\n"
            "    version: 2.0.0\n"
            "    repository: oci://example.invalid/charts\n",
        )
        self.config = self.write(
            "images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": name,
                            "component": component,
                            "chart": f"services/{component}/chart",
                            "repository": repository,
                            "context": f"services/{component}",
                            "dockerfile": f"services/{component}/Dockerfile",
                            "sources": [f"services/{component}"],
                            "excludes": [],
                            **({"tag_path": tag_path} if tag_path else {}),
                        }
                        for name, component, repository, tag_path in (
                            ("api", "api", "api", None),
                            ("worker", "worker", "worker", None),
                            ("worker-sidecar", "worker", "worker/sidecar", "sidecar.image.tag"),
                        )
                    ],
                }
            ),
        )

    def test_plan_lists_every_variant_of_a_service(self) -> None:
        plan = ci.image_plan(self.root, ["worker"], config_path=self.config)
        self.assertEqual(
            [(item["name"], item["reference"]) for item in plan],
            [
                ("worker", f"{ci.REGISTRY}/worker"),
                ("worker-sidecar", f"{ci.REGISTRY}/worker/sidecar"),
            ],
        )

    def test_plan_without_a_filter_returns_everything(self) -> None:
        plan = ci.image_plan(self.root, None, config_path=self.config)
        self.assertEqual([item["name"] for item in plan], ["api", "worker", "worker-sidecar"])

    def test_plan_rejects_an_unknown_service(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "No image is configured for: nope"):
            ci.image_plan(self.root, ["nope"], config_path=self.config)

    def test_only_the_named_service_is_pinned(self) -> None:
        overlay = ci.candidate_values(
            self.root, "dev-1", config_path=self.config, services=["worker"]
        )
        # api keeps its chart defaults by being absent from the overlay entirely.
        self.assertEqual(
            overlay,
            {"worker": {"image": {"tag": "dev-1"}, "sidecar": {"image": {"tag": "dev-1"}}}},
        )

    def test_no_filter_still_pins_everything(self) -> None:
        overlay = ci.candidate_values(
            self.root, "develop-abc1234", config_path=self.config
        )
        self.assertEqual(
            overlay,
            {
                "api": {"image": {"tag": "develop-abc1234"}},
                "worker": {
                    "image": {"tag": "develop-abc1234"},
                    "sidecar": {"image": {"tag": "develop-abc1234"}},
                },
            },
        )

    def test_an_explicitly_empty_tag_does_not_invent_a_pin(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "omit TAG for the local default"):
            ci.candidate_values(self.root, "", config_path=self.config, services=["worker"])

    def test_a_custom_registry_replaces_the_configured_one(self) -> None:
        with captured_stderr():
            plan = ci.image_plan(
                self.root, ["worker"], config_path=self.config,
                registry="myregistry.example.org/helx",
            )
        self.assertEqual(
            [item["reference"] for item in plan],
            [
                "myregistry.example.org/helx/worker",
                "myregistry.example.org/helx/worker/sidecar",
            ],
        )

    def test_a_custom_registry_also_repoints_the_chart(self) -> None:
        # Pushing elsewhere is useless if the chart still names Harbor, so the
        # repository beside each tag key is rewritten too.
        overlay = ci.candidate_values(
            self.root, "dev-1", config_path=self.config, services=["worker"], registry="localhost:5000",
        )
        self.assertEqual(
            overlay,
            {
                "worker": {
                    "image": {
                        "repository": "localhost:5000/worker",
                        "tag": "dev-1",
                    },
                    "sidecar": {
                        "image": {
                            "repository": "localhost:5000/worker/sidecar",
                            "tag": "dev-1",
                        }
                    },
                }
            },
        )

    def test_without_a_registry_the_repository_is_left_alone(self) -> None:
        # Overriding it unasked would rewrite values the chart already ships.
        overlay = ci.candidate_values(
            self.root, "dev-1", config_path=self.config, services=["worker"]
        )
        self.assertEqual(
            overlay,
            {"worker": {"image": {"tag": "dev-1"}, "sidecar": {"image": {"tag": "dev-1"}}}},
        )

    def test_a_registry_without_the_project_path_warns_but_still_builds(self) -> None:
        # Forgetting /helxplatform yields references nothing was pushed to, but
        # hosting at the registry root is legal, so this warns rather than fails.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            plan = ci.image_plan(
                self.root, ["worker"], config_path=self.config,
                registry="myregistry.example.org",
            )
        self.assertEqual(plan[0]["reference"], "myregistry.example.org/worker")
        message = stderr.getvalue()
        self.assertIn("::warning::", message)
        self.assertIn(ci.REGISTRY_PROJECT, message)
        self.assertIn("myregistry.example.org/<image>", message)

    def test_a_localhost_registry_is_exempt_from_the_warning(self) -> None:
        # A scratch registry beside a kind cluster serves from its root, so the
        # missing project path is intended and nagging about it trains it away.
        for registry in ("localhost:5000", "localhost", "localhost:5000/scratch"):
            with self.subTest(registry=registry):
                stderr = io.StringIO()
                with contextlib.redirect_stderr(stderr):
                    ci.image_plan(
                        self.root, ["worker"], config_path=self.config,
                        registry=registry,
                    )
                self.assertEqual(stderr.getvalue(), "")

    def test_a_hostname_merely_containing_localhost_still_warns(self) -> None:
        # Only the literal localhost host is exempt; a remote registry that
        # happens to spell it is still a real missing project path.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ci.image_plan(
                self.root, ["worker"], config_path=self.config,
                registry="localhost.example.org",
            )
        self.assertIn("::warning::", stderr.getvalue())

    def test_a_registry_with_the_project_path_is_silent(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ci.image_plan(
                self.root, ["worker"], config_path=self.config,
                registry=f"myregistry.example.org/{ci.REGISTRY_PROJECT}",
            )
        self.assertEqual(stderr.getvalue(), "")

    def test_the_default_registry_never_warns(self) -> None:
        # It ends in the project path by construction; a warning here would fire
        # on every ordinary build.
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            ci.image_plan(self.root, ["worker"], config_path=self.config)
        self.assertEqual(stderr.getvalue(), "")

    def test_an_invalid_registry_is_rejected_before_anything_is_built(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "registry path segment"):
            ci.image_plan(
                self.root, ["worker"], config_path=self.config,
                registry="registry.example.org/Helx",
            )

    def test_literal_tag_is_validated(self) -> None:
        for bad in ("not a tag", "-leading", "x" * 200):
            with self.subTest(tag=bad), self.assertRaisesRegex(ci.CIError, "valid OCI image tag"):
                ci.candidate_values(
                    self.root, bad, config_path=self.config, services=["worker"]
                )


class ImagePlanContractTests(TempTreeTest):
    """The Makefile reads image-plan positionally, so the column order is a contract.

    Reordering the printed fields would keep every other test green while making
    the Makefile push to the wrong image reference, so both halves are pinned here.
    """

    COLUMNS = ("component", "name", "reference", "context", "dockerfile")

    def setUp(self) -> None:
        super().setUp()
        self.write_chart("services/api/chart", name="api", app_version="1.0.0")
        self.write("services/api/Dockerfile", "FROM scratch\n")
        self.write(
            ".github/ci/images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": "api",
                            "component": "api",
                            "chart": "services/api/chart",
                            "repository": "renamed-api",
                            "context": "services/api",
                            "dockerfile": "services/api/Dockerfile",
                            "sources": ["services/api"],
                            "excludes": [],
                        }
                    ],
                }
            ),
        )

    def run_cli(self, *argv: str) -> list[list[str]]:
        buffer = io.StringIO()
        with patch.object(ci, "ROOT", self.root), contextlib.redirect_stdout(buffer):
            with captured_stderr() as errors:
                self.assertEqual(ci.main(list(argv)), 0)
        self.stderr = errors.getvalue()
        return [line.split("\t") for line in buffer.getvalue().splitlines() if line]

    def test_cli_emits_the_documented_columns_in_order(self) -> None:
        rows = self.run_cli("image-plan")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(len(row), len(self.COLUMNS))
        plan = ci.image_plan(self.root, None)
        self.assertEqual(
            rows, [[str(item[column]) for column in self.COLUMNS] for item in plan]
        )

    def test_reference_is_registry_plus_repository_not_the_service_name(self) -> None:
        # The 'ui' service publishes 'helx-ui', so the reference cannot be derived
        # from the service name in shell; it has to come from this column.
        (row,) = self.run_cli("image-plan")
        self.assertEqual(row[self.COLUMNS.index("reference")], f"{ci.REGISTRY}/renamed-api")

    def test_cli_registry_flag_replaces_the_reference_prefix(self) -> None:
        (row,) = self.run_cli("image-plan", "--registry", "https://reg.example.org/team/")
        self.assertEqual(
            row[self.COLUMNS.index("reference")], "reg.example.org/team/renamed-api"
        )
        # The missing-project warning must stay on stderr: the Makefile reads
        # this plan from stdout, and a stray line would be parsed as an image.
        self.assertIn("::warning::", self.stderr)

    def test_makefile_read_order_matches_the_cli(self) -> None:
        makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not makefile.is_file():  # pragma: no cover - only when run outside the repo
            self.skipTest("Makefile not present")
        found = re.findall(r"read -r ([a-z_ ]+?)\s*;", makefile.read_text(encoding="utf-8"))
        self.assertTrue(found, "no 'read -r' consumer found in the Makefile")
        for names in found:
            self.assertEqual(tuple(names.split()), self.COLUMNS)

    def test_every_makefile_image_plan_with_services_honours_the_registry(self) -> None:
        # build, load, and push must agree on the reference, or one of them
        # silently operates on images the others never touched.
        makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not makefile.is_file():  # pragma: no cover - only when run outside the repo
            self.skipTest("Makefile not present")
        text = makefile.read_text(encoding="utf-8")
        self.assertIn('--registry "$(IMAGE_REGISTRY)"', text)
        calls = re.findall(r"\$\(CI_SCRIPT\) image-plan([^;\\\n]*)", text)
        self.assertTrue(calls, "no image-plan call found in the Makefile")
        # A bare listing needs no flags; anything that selects images must take
        # them from the shared variable, or build, load, and push would drift.
        selective = [
            flags.strip()
            for flags in calls
            if flags.strip() and not flags.strip().startswith("|")
        ]
        self.assertTrue(selective, "no image-plan call passes flags")
        for flags in selective:
            self.assertIn("$(IMAGE_PLAN_FLAGS)", flags)


class ServicesAllTests(unittest.TestCase):
    """SERVICES=all is a Makefile-side shorthand, so ci.py must never see it.

    The expansion happens in $(RESOLVED_SERVICES); anything that forwarded the
    raw $(SERVICES) instead would reach --services with the literal word 'all'
    and fail the inventory check, so each consumer is pinned here.
    """

    def setUp(self) -> None:
        self.makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not self.makefile.is_file():  # pragma: no cover - only outside the repo
            self.skipTest("Makefile not present")
        self.text = self.makefile.read_text(encoding="utf-8")

    def test_all_is_expanded_from_the_image_plan_component_column(self) -> None:
        # Column 1 is 'component', which is the name --services matches on.
        self.assertRegex(
            self.text,
            r"ALL_IMAGE_SERVICES\s*=\s*\$\(shell \$\(PYTHON\) \$\(CI_SCRIPT\) image-plan \| cut -f1",
        )
        self.assertRegex(
            self.text,
            r"RESOLVED_SERVICES\s*=\s*\$\(if \$\(filter all,\$\(SERVICES\)\),"
            r"\$\(ALL_IMAGE_SERVICES\),\$\(SERVICES\)\)",
        )

    def test_image_plan_services_use_the_expanded_list(self) -> None:
        self.assertIn('--services "$(RESOLVED_SERVICES)"', self.text)
        self.assertNotIn('--services "$(SERVICES)"', self.text)

    def test_every_target_reading_services_rejects_all_plus_names(self) -> None:
        # 'all ui' would expand to every service and silently drop the 'ui' the
        # caller clearly meant something by, so both entry points guard first:
        # require-services for the image targets, and the chart target directly,
        # since SERVICES is optional there and it calls no other guard.
        self.assertIn("define check-services", self.text)
        guarded = re.findall(
            r"^(?:define (require-services)|(build-helx-chart):[^\n]*)\n\t\$\(call check-services\)$",
            self.text,
            re.MULTILINE,
        )
        self.assertEqual(
            {name for pair in guarded for name in pair if name},
            {"require-services", "build-helx-chart"},
        )

    def test_no_component_is_named_all(self) -> None:
        # A service literally called 'all' would be unreachable: the Makefile
        # expands the name away before ci.py ever sees it.
        components = set(ci.component_images(SCRIPT.resolve().parents[2]))
        self.assertTrue(components)
        self.assertNotIn("all", components)


class HelpLayoutTests(unittest.TestCase):
    """The Makefile is the source of truth for rendered help-topic order."""

    SECTIONS = (
        (
            '##@ ci Developer checks (see README.md "DevEx")',
            (
                "ci-pip-install",
                "ci-validate-everything",
                "ci-check-versions",
                "ci-tests",
                "ci-tests-all",
                "pre-push",
                "install-hooks",
                "pull-develop",
            ),
        ),
        (
            "##@ locks Chart.lock maintenance",
            ("sync-locks", "sync-helx-lock", "check-locks"),
        ),
        (
            "##@ build Building and inspecting one service",
            (
                "build-chart",
                "locked-deps",
                "candidate-version",
                "build-common-chart",
                "docker-build",
            ),
        ),
        (
            '##@ local-dev Deploying a local build (see README.md "DevEx")',
            (
                "build-helx-images",
                "load-helx-images",
                "push-helx-images",
                "build-helx-chart",
                "helm-deploy-from-local",
            ),
        ),
        (
            "##@ local-dev Deploying a published candidate",
            ("chart-registry-login", "helm-deploy-from-ghcr"),
        ),
        ("##@ local-dev Tearing down a release", ("uninstall-release",)),
    )

    def test_sections_are_single_ordered_blocks(self) -> None:
        makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not makefile.is_file():  # pragma: no cover - only outside the repo
            self.skipTest("Makefile not present")
        text = makefile.read_text(encoding="utf-8")

        starts = []
        for marker, targets in self.SECTIONS:
            self.assertEqual(text.count(marker), 1, f"reopened help section: {marker}")
            start = text.index(marker)
            starts.append(start)
            next_start = text.find("\n##@", start + 1)
            if next_start < 0:
                next_start = len(text)
            found = re.findall(r"^([A-Za-z0-9_-]+):", text[start:next_start], re.MULTILINE)
            self.assertEqual(found, list(targets), marker)

        self.assertEqual(starts, sorted(starts))
        for target, topic in (
            ("help-locks", "locks"),
            ("help-build", "build"),
            ("help-local-dev", "local-dev"),
        ):
            with self.subTest(target=target):
                self.assertRegex(
                    text,
                    rf"(?m)^{target}:\n\t@awk -f \$\(HELP_AWK\) -v topic={topic} \$\(THIS_MAKEFILE\)$",
                )

    def test_makefile_comments_fit_100_columns(self) -> None:
        makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not makefile.is_file():  # pragma: no cover - only outside the repo
            self.skipTest("Makefile not present")

        overlong_comments = [
            line
            for line in makefile.read_text(encoding="utf-8").splitlines()
            if line.startswith("#") and len(line) > 100
        ]
        self.assertEqual(overlong_comments, [])

    def test_help_output_wraps_to_help_width(self) -> None:
        makefile = SCRIPT.resolve().parents[2] / "Makefile"
        if not makefile.is_file():  # pragma: no cover - only outside the repo
            self.skipTest("Makefile not present")

        environment = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "HELP_WIDTH")}
        widest: dict[int, int] = {}
        for help_width in (80, 120):
            for target in (
                "help",
                "help-subtrees",
                "help-ci",
                "help-build",
                "help-local-dev",
                "help-locks",
                "help-all-vars",
            ):
                with self.subTest(target=target, help_width=help_width):
                    result = subprocess.run(
                        ["make", "--no-print-directory", target],
                        cwd=makefile.parent,
                        env={**environment, "HELP_WIDTH": str(help_width)},
                        stdin=subprocess.DEVNULL,
                        check=True,
                        text=True,
                        capture_output=True,
                    )
                    lengths = [len(line) for line in result.stdout.splitlines()]
                    self.assertEqual([n for n in lengths if n > help_width], [])
                    widest[help_width] = max(widest.get(help_width, 0), *lengths)
        # A wider HELP_WIDTH is actually used, not just tolerated.
        self.assertGreater(widest[120], 80)

    def test_help_wraps_each_target_description_as_one_paragraph(self) -> None:
        root = SCRIPT.resolve().parents[2]
        # Pin the width the expected text is wrapped to: run from a terminal,
        # make help otherwise wraps to that terminal's width instead.
        environment = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "HELP_WIDTH")}
        result = subprocess.run(
            ["make", "--no-print-directory", "help-ci"],
            cwd=root,
            env={**environment, "HELP_WIDTH": "80"},
            check=True,
            text=True,
            capture_output=True,
        )

        self.assertIn(
            "  make ci-pip-install          Create the virtualenv and install the CI\n"
            "                               requirements into it. [VENV, BOOTSTRAP_PYTHON]",
            result.stdout,
        )
        self.assertIn(
            "  make ci-check-versions       Require version bumps for anything whose artifact\n"
            "                               changed. [BASE, CHECK_VERSIONS_FLAGS, PYTHON,\n"
            "                               VENV]",
            result.stdout,
        )


class RegistryUrlTests(unittest.TestCase):
    """A registry base URL is normalized into an image reference prefix."""

    def test_accepted_forms(self) -> None:
        for value, expected in (
            ("containers.renci.org/helxplatform", "containers.renci.org/helxplatform"),
            ("https://myregistry.azurecr.io/helx", "myregistry.azurecr.io/helx"),
            ("http://registry.example.org/a/b/", "registry.example.org/a/b"),
            ("localhost:5000", "localhost:5000"),
            ("  registry.example.org/team_1  ", "registry.example.org/team_1"),
        ):
            with self.subTest(value=value):
                self.assertEqual(ci.validate_registry(value), expected)

    def test_rejected_forms(self) -> None:
        for value in (
            "",
            "   ",
            "reg example.org",
            "reg.example.org/Team",
            "reg.example.org/a//b",
            "-reg.example.org",
        ):
            with self.subTest(value=value), self.assertRaises(ci.CIError):
                ci.validate_registry(value)


class UmbrellaAboveReleaseTests(GitFixtureTest):
    """The umbrella is judged against the last release, not every base revision."""

    fixture_attributes = ("base",)

    def setUp(self) -> None:
        super().setUp()
        self.empty_images = {"registry": ci.REGISTRY, "images": []}

    def build_fixture(self) -> None:
        self.write_chart("services/api/chart", name="api", version="1.0.0", app_version="1.0.0")
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart("deploy/helm/helx-chart", name="helx", version="4.6.2")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def release(self, version: str) -> None:
        self.git("tag", f"v{version}")

    def set_umbrella(self, version: str) -> None:
        chart = self.root / "deploy/helm/helx-chart/Chart.yaml"
        chart.write_text(
            chart.read_text().replace("version: 4.6.2", f"version: {version}"), encoding="utf-8"
        )

    def touch_umbrella(self) -> None:
        chart = self.root / "deploy/helm/helx-chart/Chart.yaml"
        chart.write_text(chart.read_text() + "description: pins moved\n", encoding="utf-8")

    def check(self, *, release_ref: str = "HEAD") -> None:
        # The fixture has no remote, so its own history stands in for main.
        with patch.object(ci, "load_images_config", return_value=self.empty_images):
            ci.check_versions(
                self.root, self.base, include_untracked=True,
                release_ref=release_ref,
            )

    def test_last_released_version_picks_the_highest_tag(self) -> None:
        self.assertIsNone(ci.last_released_version(self.root, "HEAD"))
        self.release("4.6.2")
        self.set_umbrella("4.7.0")
        self.commit("release 4.7.0")
        self.release("4.7.0")
        for tag in ("not-a-release", "v-bogus"):
            self.git("tag", tag)
        self.assertEqual(ci.last_released_version(self.root, "HEAD"), "4.7.0")

    def test_a_tag_naming_another_umbrella_version_is_not_a_release(self) -> None:
        self.release("4.6.2")
        self.git("tag", "v6.4.4")  # Same commit, whose umbrella says 4.6.2.
        self.assertEqual(ci.last_released_version(self.root, "HEAD"), "4.6.2")

    def test_a_subtree_upstream_tag_is_not_a_release(self) -> None:
        # A merge-mode subtree puts the upstream's commits, and so its tags,
        # into main's history, but they carry no umbrella chart.
        self.release("4.6.2")
        empty_tree = self.git("hash-object", "-w", "-t", "tree", "/dev/null").stdout.strip()
        upstream = self.git("commit-tree", empty_tree, "-m", "helx-ui 6.4.4").stdout.strip()
        self.git("merge", "-q", "-s", "ours", "--allow-unrelated-histories", "--no-edit", upstream)
        self.git("tag", "v6.4.4", upstream)
        self.assertEqual(ci.last_released_version(self.root, "HEAD"), "4.6.2")

    def test_a_tag_off_the_release_ref_is_not_a_release(self) -> None:
        self.release("4.6.2")
        self.git("checkout", "-q", "-b", "side")
        self.set_umbrella("9.0.0")
        self.commit("bump on a branch that never reached main")
        self.release("9.0.0")
        self.git("checkout", "-q", "-")
        self.assertEqual(ci.last_released_version(self.root, "HEAD"), "4.6.2")
        self.assertEqual(ci.last_released_version(self.root, "side"), "9.0.0")

    def test_a_stray_tag_does_not_raise_the_floor(self) -> None:
        self.release("4.6.2")
        self.git("tag", "v6.4.4")
        self.set_umbrella("4.7.0")
        self.commit("open 4.7.0")
        self.touch_umbrella()
        self.check()

    def test_an_unavailable_release_ref_is_an_error_not_an_absent_floor(self) -> None:
        self.release("4.6.2")
        self.touch_umbrella()
        with self.assertRaisesRegex(ci.CIError, "Release ref 'origin/main' is not available"):
            self.check(release_ref="origin/main")

    def test_with_no_release_the_umbrella_is_unconstrained(self) -> None:
        # Nothing is published, so there is nothing to sit above.
        self.touch_umbrella()
        self.check()

    def test_matching_the_last_release_is_rejected(self) -> None:
        self.release("4.6.2")
        self.touch_umbrella()
        with self.assertRaisesRegex(ci.CIError, "must sit above the last published release"):
            self.check()

    def test_sitting_above_the_release_needs_no_further_bump(self) -> None:
        self.release("4.6.2")
        self.set_umbrella("4.7.0")
        self.git("add", "-A")
        self.git("commit", "-qm", "open 4.7.0")
        # A later change leaves the version alone and still passes.
        self.touch_umbrella()
        self.check()

    def test_merging_a_hotfix_release_back_may_match_the_tag(self) -> None:
        self.release("4.6.2")
        self.set_umbrella("4.6.3")
        self.touch_umbrella()
        self.git("add", "-A")
        self.git("commit", "-qm", "hotfix 4.6.3")
        self.release("4.6.3")
        # develop was still at 4.6.2; its tree now matches v4.6.3 exactly.
        self.check()
        self.write("deploy/helm/helx-chart/values.yaml", "develop: only\n")
        with self.assertRaisesRegex(ci.CIError, "identical to v4.6.3's"):
            self.check()

    def test_into_main_the_umbrella_must_increase_over_its_base(self) -> None:
        self.release("4.6.2")
        self.touch_umbrella()
        with self.assertRaisesRegex(
            ci.CIError, "chart version must increase above '4.6.2'; current value is '4.6.2'"
        ):
            self.check(release_ref=self.base)

    def test_regression_against_the_base_is_rejected(self) -> None:
        self.set_umbrella("4.0.0")
        self.commit("release 4.0.0")
        self.release("4.0.0")
        self.write_chart("deploy/helm/helx-chart", name="helx", version="4.6.2")
        self.commit("open 4.6.2")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        # 4.5.0 is above the release but below the base.
        self.set_umbrella("4.5.0")
        with self.assertRaisesRegex(ci.CIError, "must not decrease below"):
            self.check()

    def test_the_retired_flags_still_parse(self) -> None:
        # Older invocations keep working; the release rule is the only mode.
        for flag in ("--above-release", "--umbrella-above-release"):
            with self.subTest(flag=flag):
                ci.parse_args(["check-versions", "--base", "develop", flag])
        args = ci.parse_args(["check-versions", "--base", "develop"])
        self.assertEqual(args.release_ref, "origin/main")


class ServiceAboveReleaseTests(GitFixtureTest):
    """Service charts and appVersions are judged against what main has published.

    History: an initial commit without the api chart, then "released" (what
    main has published, api 6.0.4), then the base (develop, api 6.0.5).
    """

    fixture_attributes = ("base", "unreleased")

    def setUp(self) -> None:
        super().setUp()
        self.images = {
            "registry": ci.REGISTRY,
            "images": [{
                "name": "api", "component": "api", "chart": "services/api/chart",
                "repository": "api", "context": "services/api",
                "dockerfile": "services/api/Dockerfile",
                "sources": ["services/api"], "excludes": ["services/api/chart"],
            }],
        }

    def build_fixture(self) -> None:
        self.write_chart("deploy/helm/helx-common/chart", name="helx-common")
        self.write_chart("deploy/helm/helx-chart", name="helx", version="4.6.2")
        self.commit("before api existed")
        self.unreleased = self.git("rev-parse", "HEAD").stdout.strip()
        self.set_api(version="6.0.4", app_version="6.0.4")
        self.write("services/api/Dockerfile", "FROM scratch\n")
        self.commit("release api 6.0.4")
        self.git("branch", "released")
        self.set_api(version="6.0.5", app_version="6.0.5")
        self.commit("open api 6.0.5")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def set_api(self, *, version: str | None = None, app_version: str | None = None) -> None:
        chart = self.root / "services/api/chart/Chart.yaml"
        data = ci.read_yaml(chart) if chart.exists() else {}
        self.write_chart(
            "services/api/chart",
            name="api",
            version=version or data["version"],
            app_version=app_version or data["appVersion"],
        )

    def sync_with_main(self) -> None:
        """Make the base, and the working tree, match what main published."""
        self.base = self.git("rev-parse", "released").stdout.strip()
        self.set_api(version="6.0.4", app_version="6.0.4")

    def touch_chart(self) -> None:
        self.write("services/api/chart/templates/configmap.yaml", "kind: ConfigMap\n")

    def touch_image(self) -> None:
        self.write("services/api/main.go", "package main\n")

    def check(self, *, release_ref: str = "released") -> None:
        with patch.object(ci, "load_images_config", return_value=self.images):
            ci.check_versions(
                self.root, self.base, include_untracked=True,
                release_ref=release_ref,
            )

    def test_staying_at_the_base_version_passes_when_above_main(self) -> None:
        # main has 6.0.4, develop already opened 6.0.5: a second pull request
        # editing api leaves it at 6.0.5 and does not burn 6.0.6.
        self.touch_chart()
        self.check()

    def test_matching_main_is_rejected(self) -> None:
        # develop has just been synced with main, so the first change must bump.
        self.sync_with_main()
        self.touch_chart()
        with self.assertRaises(ci.CIError) as raised:
            self.check()
        self.assertEqual(
            str(raised.exception),
            "Version checks failed:\n"
            "- services/api/chart chart version must increase above '6.0.4'; current "
            "value is '6.0.4'. It must sit above the version released has published "
            "unless its packaged files are identical to released's, so this pull "
            "request needs to choose the next version",
        )

    def test_going_below_the_base_is_rejected(self) -> None:
        # Still above main, but a merge conflict resolved the wrong way.
        self.set_api(version="6.0.6")
        self.commit("open api 6.0.6")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.set_api(version="6.0.5")
        with self.assertRaisesRegex(
            ci.CIError, "services/api/chart chart version must not decrease below '6.0.6'"
        ):
            self.check()

    def test_a_chart_missing_on_main_is_unconstrained(self) -> None:
        # Version and appVersion equal the base, and nothing is released to sit
        # above. The same tree fails against "released"; see the matching tests.
        self.sync_with_main()
        self.touch_chart()
        self.touch_image()
        self.check(release_ref=self.unreleased)

    def test_app_version_staying_at_the_base_passes_when_above_main(self) -> None:
        self.touch_image()
        self.check()

    def test_app_version_into_main_requires_a_bump(self) -> None:
        # Into main the base is the release, so staying at 6.0.5 is not enough.
        self.touch_image()
        with self.assertRaisesRegex(
            ci.CIError, r"api appVersion must increase above '6.0.5'; current value is '6.0.5'$"
        ):
            self.check(release_ref=self.base)

    def test_app_version_matching_main_is_rejected(self) -> None:
        self.sync_with_main()
        self.touch_image()
        with self.assertRaisesRegex(
            ci.CIError,
            "api appVersion must increase above '6.0.4'; current value is '6.0.4'. "
            "It must sit above the appVersion released has published",
        ):
            self.check()

    def test_app_version_going_below_the_base_is_rejected(self) -> None:
        self.set_api(app_version="6.0.6")
        self.commit("api app 6.0.6")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.set_api(app_version="6.0.5")
        self.touch_image()
        with self.assertRaisesRegex(ci.CIError, "api appVersion must not decrease below '6.0.6'"):
            self.check()

    def hotfix_main(self) -> None:
        """main ships hotfix 6.0.5 over develop's 6.0.4, then develop merges it back.

        The base is develop at the old release; the tree is exactly main's.
        """
        self.git("checkout", "-q", "released")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.set_api(version="6.0.5", app_version="6.0.5")
        self.touch_chart()
        self.touch_image()
        self.commit("hotfix api 6.0.5")

    def test_merging_a_hotfix_back_may_match_main(self) -> None:
        self.hotfix_main()
        self.check()

    def test_matching_main_with_different_chart_content_is_rejected(self) -> None:
        self.hotfix_main()
        self.write("services/api/chart/templates/develop-only.yaml", "kind: ConfigMap\n")
        with self.assertRaisesRegex(
            ci.CIError,
            "services/api/chart chart version must increase above '6.0.5'.*unless its "
            "packaged files are identical",
        ):
            self.check()

    def test_app_version_matching_main_with_different_sources_is_rejected(self) -> None:
        self.hotfix_main()
        self.write("services/api/main.go", "package main // develop only\n")
        with self.assertRaisesRegex(
            ci.CIError,
            "api appVersion must increase above '6.0.5'.*unless its sources are identical",
        ):
            self.check()

    def test_an_unavailable_release_ref_is_an_error_not_an_absent_floor(self) -> None:
        # Only resolved once something needs a floor, so unrelated changes pass.
        self.check(release_ref="origin/main")
        self.touch_chart()
        with self.assertRaisesRegex(ci.CIError, "Release ref 'origin/main' is not available"):
            self.check(release_ref="origin/main")

    def regress_umbrella(self) -> None:
        """An unrelated error, so a release lookup failure must not hide it."""
        self.write_chart("deploy/helm/helx-chart", name="helx", version="4.6.1")

    def test_an_unavailable_release_ref_is_listed_once_with_other_errors(self) -> None:
        # The umbrella and the api chart both need the ref; the image fails on
        # its missing appVersion before it would look.
        self.write_chart("deploy/helm/helx-chart", name="helx", version="4.6.2", chart_type="application")
        self.write_chart("services/api/chart", name="api", version="6.0.5")
        self.touch_image()
        with self.assertRaises(ci.CIError) as raised:
            self.check(release_ref="origin/main")
        message = str(raised.exception)
        self.assertIn("services/api/chart/Chart.yaml is missing top-level 'appVersion'", message)
        self.assertEqual(message.count("Release ref 'origin/main' is not available"), 1)

    def test_a_chart_released_without_app_version_gives_its_image_no_floor(self) -> None:
        # main released api chart-only; develop has since added its image.
        self.git("checkout", "-q", "-b", "no-app", "released")
        self.write_chart("services/api/chart", name="api", version="6.0.4")
        self.commit("release api without appVersion")
        self.git("checkout", "-q", "-")
        self.touch_image()
        self.check(release_ref="no-app")

    def test_an_unreadable_app_version_is_listed_with_other_errors(self) -> None:
        self.regress_umbrella()
        self.write_chart("services/api/chart", name="api", version="6.0.5")
        self.touch_image()
        with self.assertRaises(ci.CIError) as raised:
            self.check()
        message = str(raised.exception)
        self.assertIn("deploy/helm/helx-chart chart version must not decrease below '4.6.2'", message)
        self.assertIn("services/api/chart/Chart.yaml is missing top-level 'appVersion'", message)

    def test_a_base_without_app_version_has_nothing_to_increase_over(self) -> None:
        # api was chart-only on the base, and this pull request adds its image.
        self.write_chart("services/api/chart", name="api", version="6.0.5")
        self.commit("api without an image")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.set_api(version="6.0.6", app_version="6.0.5")
        self.touch_image()
        self.check()
        self.check(release_ref=self.base)


class UnreleasedImageTests(GitFixtureTest):
    """A local build should say so before a cluster finds v<appVersion> missing.

    History: "early" has only api 1.0.0; "released" (what main has published)
    adds worker 2.0.0, which owns two images. The working tree starts there.
    """

    def build_fixture(self) -> None:
        self.write(
            "images.yaml",
            json.dumps(
                {
                    "registry": ci.REGISTRY,
                    "images": [
                        {
                            "name": name,
                            "component": component,
                            "chart": f"services/{component}/chart",
                            "repository": repository,
                            "context": f"services/{component}",
                            "dockerfile": f"services/{component}/Dockerfile",
                            "sources": [f"services/{component}"],
                            "excludes": [],
                            **({"tag_path": tag_path} if tag_path else {}),
                        }
                        for name, component, repository, tag_path in (
                            ("api", "api", "api", None),
                            ("worker", "worker", "worker", None),
                            ("worker-sidecar", "worker", "worker/sidecar", "sidecar.image.tag"),
                        )
                    ],
                }
            ),
        )
        self.write_umbrella()
        self.write(
            "deploy/helm/helx-chart/values.yaml",
            "api:\n  enabled: true\nworker:\n  enabled: true\n",
        )
        self.set_chart("api", "1.0.0", "1.0.0", values='image:\n  tag: ""\n')
        self.commit("api 1.0.0")
        self.git("branch", "early")
        self.set_chart(
            "worker", "2.0.0", "2.0.0",
            values='image:\n  tag: ""\nsidecar:\n  image:\n    tag: ""\n',
        )
        self.commit("worker 2.0.0")
        self.git("branch", "released")

    def write_umbrella(self, *, api: str = "1.0.0", worker: str = "2.0.0") -> None:
        """Pin both charts in the umbrella's Chart.yaml and its matching lock."""
        dependencies = "dependencies:\n" + "".join(
            f"  - name: {name}\n    version: {version}\n"
            "    repository: oci://example.invalid/charts\n"
            for name, version in (("api", api), ("worker", worker))
        )
        self.write_chart(
            "deploy/helm/helx-chart", name="helx", version="4.6.2", dependencies=dependencies
        )
        self.write("deploy/helm/helx-chart/Chart.lock", dependencies)

    def set_chart(
        self, component: str, version: str, app_version: str, *, values: str | None = None
    ) -> None:
        self.write_chart(
            f"services/{component}/chart",
            name=component,
            version=version,
            app_version=app_version,
        )
        if values is not None:
            self.write(f"services/{component}/chart/values.yaml", values)

    def unreleased(
        self, pinned: list[str] | None = None, release_ref: str = "released"
    ) -> list[tuple[dict[str, Any], str, str | None]]:
        return ci.unreleased_images(
            self.root, pinned, release_ref=release_ref, config_path=self.root / "images.yaml"
        )

    def found(
        self, pinned: list[str] | None = None, release_ref: str = "released"
    ) -> list[tuple[str, str, str | None]]:
        return [
            (image["name"], local, released)
            for image, local, released in self.unreleased(pinned, release_ref)
        ]

    def test_charts_matching_main_are_released(self) -> None:
        self.assertEqual(self.found(), [])

    def test_an_image_change_not_yet_on_main_is_reported(self) -> None:
        self.set_chart("api", "1.0.1", "1.1.0")
        self.write_umbrella(api="1.0.1")
        self.assertEqual(self.found(), [("api", "1.1.0", "1.0.0")])

    def test_every_image_of_an_unreleased_chart_is_reported(self) -> None:
        self.set_chart("worker", "2.0.1", "2.1.0")
        self.write_umbrella(worker="2.0.1")
        self.assertEqual(
            self.found(),
            [("worker", "2.1.0", "2.0.0"), ("worker-sidecar", "2.1.0", "2.0.0")],
        )

    def test_a_pinned_service_uses_its_own_tag(self) -> None:
        self.set_chart("api", "1.0.1", "1.1.0")
        self.write_umbrella(api="1.0.1")
        self.assertEqual(self.found(["api"]), [])

    def test_only_a_build_pinning_something_takes_a_chart_off_the_lock(self) -> None:
        # The umbrella still pins api 1.0.0. A build pinning nothing matches
        # local charts by version too, so it pulls the published api 1.0.0,
        # whose image main built. Pinning anything makes it a local build,
        # which takes the local api by name, along with its unbuilt image.
        self.set_chart("api", "1.0.1", "1.1.0")
        self.assertEqual(self.found(), [])
        self.assertEqual(self.found(["worker"]), [("api", "1.1.0", "1.0.0")])

    def test_a_tag_set_in_values_is_not_judged(self) -> None:
        self.set_chart("api", "1.0.1", "1.1.0")
        self.write_umbrella(api="1.0.1")
        with self.subTest("umbrella values"):
            self.write(
                "deploy/helm/helx-chart/values.yaml",
                "api:\n  image:\n    tag: custom\nworker:\n  enabled: true\n",
            )
            self.assertEqual(self.found(), [])
        self.write("deploy/helm/helx-chart/values.yaml", "api:\n  enabled: true\n")
        with self.subTest("chart values"):
            self.write("services/api/chart/values.yaml", "image:\n  tag: custom\n")
            self.assertEqual(self.found(), [])

    def test_an_app_version_below_main_was_released_on_the_way_up(self) -> None:
        self.set_chart("api", "1.0.0", "0.9.0")
        self.assertEqual(self.found(), [])

    def test_a_chart_main_never_published_is_reported(self) -> None:
        self.assertEqual(
            self.found(release_ref="early"),
            [("worker", "2.0.0", None), ("worker-sidecar", "2.0.0", None)],
        )

    def test_an_unavailable_release_ref_is_an_error(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "not available"):
            self.found(release_ref="missing")

    def test_the_warning_names_each_image_and_how_to_override_it(self) -> None:
        self.set_chart("api", "1.0.1", "1.1.0")
        self.write_umbrella(api="1.0.1")
        text = ci.unreleased_images_warning(self.unreleased(release_ref="early"), "early")
        self.assertIn(f"{ci.REGISTRY}/api:v1.1.0  (early has appVersion 1.0.0)", text)
        self.assertIn(f"{ci.REGISTRY}/worker/sidecar:v2.0.0  (not on early yet)", text)
        self.assertIn(
            'HELM_FLAGS="--set api.image.tag=develop-<short-sha> '
            "--set worker.image.tag=develop-<short-sha> "
            '--set worker.sidecar.image.tag=develop-<short-sha>"',
            text,
        )



class PrivilegeEscalationTests(TempTreeTest):
    def write_platform(self, platform: str, *environments: str) -> None:
        self.write(f"deploy/helm/values/{platform}/defaults/values.yaml", "{}\n")
        for environment in environments:
            self.write(f"deploy/helm/values/{platform}/envs/{environment}/values.yaml", "{}\n")

    def test_flags_unset_and_true_in_every_container_list(self) -> None:
        documents = [
            None,
            {"kind": "Service", "metadata": {"name": "ignored"}, "spec": {}},
            {
                "kind": "Deployment",
                "metadata": {"name": "app"},
                "spec": {
                    "template": {
                        "spec": {
                            "initContainers": [{"name": "init"}],
                            "containers": [
                                {
                                    "name": "main",
                                    "securityContext": {"allowPrivilegeEscalation": False},
                                },
                                {"name": "sidecar", "securityContext": None},
                            ],
                            "ephemeralContainers": [
                                {
                                    "name": "debug",
                                    "securityContext": {"allowPrivilegeEscalation": True},
                                }
                            ],
                        }
                    }
                },
            },
            {
                "kind": "CronJob",
                "metadata": {"name": "nightly"},
                "spec": {
                    "jobTemplate": {
                        "spec": {"template": {"spec": {"containers": [{"name": "job"}]}}}
                    }
                },
            },
            {"kind": "Pod", "metadata": {"name": "test"}, "spec": {"containers": [{"name": "t"}]}},
        ]
        self.assertEqual(
            ci.escalating_containers(documents),
            [
                "Deployment/app initContainers init",
                "Deployment/app containers sidecar",
                "Deployment/app ephemeralContainers debug",
                "CronJob/nightly containers job",
                "Pod/test containers t",
            ],
        )

    def test_value_sets_cover_defaults_then_each_environment_in_order(self) -> None:
        lint = self.root / "composed-lint-values.yaml"
        render = self.write(".github/helm/render-values/helx.yaml", "{}\n")
        self.write_platform("azure", "zeta", "alpha")
        # Platforms the policy does not apply to are not rendered.
        self.write_platform("sterling", "helx-test")
        defaults = self.root / "deploy/helm/values/azure/defaults/values.yaml"
        environments = self.root / "deploy/helm/values/azure/envs"

        self.assertEqual(
            ci.privilege_escalation_value_sets(self.root, "helx", lint),
            [
                ("chart defaults", [lint, render]),
                ("azure/alpha", [lint, defaults, environments / "alpha/values.yaml", render]),
                ("azure/zeta", [lint, defaults, environments / "zeta/values.yaml", render]),
            ],
        )

    def test_value_sets_require_an_environment(self) -> None:
        self.write_platform("azure")
        with self.assertRaisesRegex(ci.CIError, "envs/<name>/values.yaml"):
            ci.privilege_escalation_value_sets(self.root, "helx")

    def test_check_names_each_offending_value_set(self) -> None:
        chart = self.write_chart("deploy/helm/helx-chart", name="helx").parent
        self.write_platform("azure", "good", "bad")

        def render(chart_dir: Path, values_files: list[Path]) -> str:
            self.assertEqual(chart_dir, chart)
            unset = any(path.parent.name == "bad" for path in values_files)
            context = "{}" if unset else "{allowPrivilegeEscalation: false}"
            return (
                "kind: Pod\nmetadata: {name: probe}\n"
                f"spec: {{containers: [{{name: c, securityContext: {context}}}]}}\n"
            )

        with self.assertRaises(ci.CIError) as raised:
            ci.check_privilege_escalation(self.root, chart, render=render)
        message = str(raised.exception)
        self.assertIn("azure/bad:\n  - Pod/probe containers c", message)
        self.assertNotIn("azure/good", message)
        self.assertNotIn("chart defaults", message)

    def test_check_returns_the_value_sets_that_passed(self) -> None:
        chart = self.write_chart("deploy/helm/helx-chart", name="helx").parent
        self.write_platform("azure", "only")

        def render(chart_dir: Path, values_files: list[Path]) -> str:
            return "---\nkind: ConfigMap\nmetadata: {name: settings}\n"

        self.assertEqual(
            ci.check_privilege_escalation(self.root, chart, render=render),
            ["chart defaults", "azure/only"],
        )


class LintValuesTests(TempTreeTest):
    """Synthetic charts only; nothing here runs helm."""

    def setUp(self) -> None:
        super().setUp()
        dependencies = (
            "dependencies:\n"
            "  - name: app\n"
            "    version: 1.0.0\n"
            "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
            "  - name: other\n"
            "    alias: renamed\n"
            "    version: 1.0.0\n"
            "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
            "  - name: bare\n"
            "    version: 1.0.0\n"
            "    repository: oci://ghcr.io/helxplatform/helm-charts\n"
        )
        self.umbrella = self.write_chart(
            "deploy/helm/helx-chart", name="helx", dependencies=dependencies
        ).parent
        self.app = self.write_chart("services/app/chart", name="app").parent
        self.write_chart("services/other/chart", name="other")
        self.write_chart("services/bare/chart", name="bare")
        self.write_chart("services/loose/chart", name="loose")
        self.write(".github/helm/lint-values/app.yaml", "secret:\n  mode: existingSecret\n")
        self.write(".github/helm/lint-values/other.yaml", "enabled: true\n")
        # Not an umbrella dependency: used when linting it alone, never nested.
        self.write(".github/helm/lint-values/loose.yaml", "x: 1\n")

    def test_a_service_uses_its_own_file(self) -> None:
        self.assertEqual(ci.lint_values(self.root, self.app), {"secret": {"mode": "existingSecret"}})
        bare = self.root / "services/bare/chart"
        self.assertEqual(ci.lint_values(self.root, bare), {})

    def test_the_umbrella_nests_each_dependency_file_under_its_key(self) -> None:
        self.assertEqual(
            ci.lint_values(self.root, self.umbrella),
            {"app": {"secret": {"mode": "existingSecret"}}, "renamed": {"enabled": True}},
        )

    def test_the_umbrella_file_applies_on_top(self) -> None:
        self.write(
            ".github/helm/lint-values/helx.yaml",
            "app:\n  secret:\n    existingSecret: s\nglobal:\n  a: b\n",
        )
        self.assertEqual(
            ci.lint_values(self.root, self.umbrella),
            {
                "app": {"secret": {"mode": "existingSecret", "existingSecret": "s"}},
                "renamed": {"enabled": True},
                "global": {"a": "b"},
            },
        )

    def test_file_names_must_name_a_chart(self) -> None:
        ci.validate_lint_values(self.root)
        self.write(".github/helm/lint-values/ap.yaml", "{}\n")
        with self.assertRaisesRegex(ci.CIError, "no chart is named after: ap.yaml"):
            ci.validate_lint_values(self.root)


class WorkflowShellSyntaxTests(unittest.TestCase):
    """Every `run:` block must be valid bash.

    A stray quote in a workflow parses fine as YAML and only fails when the step
    executes in CI, which is an expensive place to learn about it. actionlint
    catches this too, but only in CI; this runs locally via `make ci-tests` and
    `make pre-push`.
    """

    def workflow_files(self) -> list[Path]:
        root = SCRIPT.resolve().parents[2] / ".github"
        return sorted(root.glob("workflows/*.yml")) + sorted(root.glob("actions/**/action.yml"))

    def run_blocks(self, path: Path) -> list[tuple[str, str]]:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        steps: list[dict] = []
        for spec in (document.get("jobs") or {}).values():
            steps.extend(spec.get("steps") or [])
        steps.extend((document.get("runs") or {}).get("steps") or [])
        return [
            (step.get("name") or "<unnamed>", step["run"])
            for step in steps
            if isinstance(step, dict) and step.get("run")
        ]

    def test_every_run_block_is_valid_bash(self) -> None:
        files = self.workflow_files()
        self.assertTrue(files, "no workflow or action files found")
        checked = 0
        for path in files:
            for name, script in self.run_blocks(path):
                with self.subTest(workflow=path.name, step=name):
                    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as handle:
                        handle.write(script)
                        temporary = handle.name
                    try:
                        result = subprocess.run(
                            ["bash", "-n", temporary], capture_output=True, text=True
                        )
                    finally:
                        Path(temporary).unlink()
                    self.assertEqual(
                        result.returncode, 0, f"{path.name} step {name!r}: {result.stderr.strip()}"
                    )
                    checked += 1
        self.assertGreater(checked, 10, "suspiciously few run blocks discovered")


class DevelopPublicationWiringTests(unittest.TestCase):
    """An empty candidate tag would select release packaging in the shared action."""

    github = SCRIPT.resolve().parents[1]

    def test_only_develop_publishes_with_the_planned_image_tag(self) -> None:
        tagged_calls = []
        for workflow in (self.github / "workflows").glob("*.yml"):
            jobs = yaml.safe_load(workflow.read_text())["jobs"]
            for job_id, job in jobs.items():
                for step in job.get("steps", []):
                    if step.get("uses") != "./.github/actions/publish-charts":
                        continue
                    inputs = step["with"]
                    if "develop-image-tag" not in inputs:
                        continue
                    tagged_calls.append((workflow.name, job_id))
                    self.assertIn("publish-images", job["needs"])
                    self.assertIn("plan-images", job["needs"])
                    self.assertEqual(jobs["plan-images"]["outputs"]["image-tag"], "${{ steps.plan.outputs.image-tag }}")
                    self.assertEqual(job["env"]["DEVELOP_IMAGE_TAG"], "${{ needs.plan-images.outputs.image-tag }}")
                    self.assertEqual(inputs["develop-image-tag"], "${{ env.DEVELOP_IMAGE_TAG }}")
                    self.assertEqual(inputs["publish"], "true")
        self.assertEqual(tagged_calls, [("develop.yml", "publish-candidate")])

    def test_candidate_bypasses_only_release_preflight_not_permission_to_push(self) -> None:
        action = yaml.safe_load((self.github / "actions/publish-charts/action.yml").read_text())
        steps = {step["id"]: step for step in action["runs"]["steps"] if "id" in step}
        self.assertEqual(action["inputs"]["develop-image-tag"]["default"], "")
        self.assertEqual(steps["preflight"]["if"], "inputs.publish == 'true' && inputs.develop-image-tag == ''")
        self.assertEqual(steps["push"]["if"], "inputs.publish == 'true' && "
                         "(inputs.develop-image-tag != '' || steps.preflight.outputs.publish-needed == 'true')")


class VersionCheckWiringTests(unittest.TestCase):
    """Checks on main must pass their base as the release.

    After a push, origin/main is the commit being checked, so reading the
    release from it would compare every version with itself and always pass.
    """

    def check_versions_step(self, workflow: str) -> str:
        path = SCRIPT.resolve().parents[1] / "workflows" / workflow
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        runs = [
            step["run"]
            for spec in document["jobs"].values()
            for step in spec.get("steps") or []
            if "check-versions" in (step.get("run") or "")
        ]
        self.assertEqual(len(runs), 1, f"expected one check-versions step in {workflow}")
        return runs[0]

    def test_a_push_to_main_judges_against_the_commit_before_it(self) -> None:
        script = self.check_versions_step("publish.yml")
        self.assertIn('--base "$BASE_SHA" --release-ref "$BASE_SHA"', script)

    def test_a_pull_request_into_main_judges_against_its_base(self) -> None:
        script = self.check_versions_step("ci.yml")
        self.assertIn('arguments+=(--release-ref "$BASE_SHA")', script)


if __name__ == "__main__":
    unittest.main()
