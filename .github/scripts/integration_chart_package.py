"""Exercise the private chart packager against a disposable, offline repository."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

SCRIPTS = Path(__file__).resolve().parent
BUILDER = Path(".github/scripts/helm-build-chart.sh")
UMBRELLA = Path("deploy/helm/helx-chart")
API = Path("services/api/chart")
WORKER = Path("services/worker/chart")
HELPER = Path("services/worker/helper")
AZURE_ENV = Path("deploy/helm/values/azure/envs/probe/values.yaml")
VERSION = "5.1.7"
TAG = "develop-b27f1fa"
REGISTRY = "local.example.invalid/helxplatform"


class ChartPackageTests(unittest.TestCase):
    def setUp(self) -> None:
        real_helm = shutil.which("helm")
        if real_helm is None:
            self.skipTest("helm is not installed")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dist = self.root / "dist"
        self.outputs = self.root / "github-output"
        for name in (BUILDER.name, "ci.py"):
            dest = self.root / BUILDER.parent / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SCRIPTS / name, dest)

        # Run real Helm for local operations only. A missing/wrong dependency
        # must fail here, never try to pull, even on a networked CI runner.
        helm = self.write(Path("bin/helm"), '''#!/bin/sh
case "$1" in
  lint|package|template) echo "$1" >> "$HOME/helm-calls"; exec "$REAL_HELM" "$@" ;;
  *) echo "offline fixture blocked: helm $*" >&2; exit 1 ;;
esac
''')
        helm.chmod(0o755)
        self.env = {
            "PATH": f"{helm.parent}{os.pathsep}{os.environ['PATH']}",
            "REAL_HELM": real_helm,
            "HOME": str(self.root),
            "TMPDIR": str(self.root),
            "KUBECONFIG": os.devnull,
            "PYTHON": sys.executable,
            "CHART_PACKAGE_DIR": str(self.dist),
            "GITHUB_OUTPUT": str(self.outputs),
        }
        self.chart(HELPER, "helper", "0.1.0", {"message": "nested source"})
        self.chart(API, "api", "1.0.0", {"replicas": 2})
        self.chart(WORKER, "worker", "2.0.0", {"replicas": 3}, [
            {"name": "helper", "version": "0.1.0", "repository": "file://../helper"},
        ])
        self.chart(UMBRELLA, "helx", VERSION, {
            "api": {"image": {"tag": "keep-api", "repository": "stock.example.invalid/api"}},
            "worker": {"image": {"tag": "keep-worker", "pullPolicy": "Never"}},
            "extra": ["preserve", "these"],
        }, [
            {"name": "api", "version": "1.0.0", "repository": "file://../../../services/api/chart"},
            {"name": "worker", "version": "2.0.0", "repository": "oci://charts.example.invalid/fixture"},
        ])
        self.write(UMBRELLA / "templates/probe.yaml", """apiVersion: v1
kind: Pod
metadata:
  name: probe
spec:
  containers:
    - name: probe
      image: fixture
      securityContext:
        allowPrivilegeEscalation: {{ and .Values.denyCandidate (eq .Values.worker.image.tag "develop-b27f1fa") | default false }}
""")
        self.write(Path("deploy/helm/values/azure/defaults/values.yaml"), "denyCandidate: false\n")
        self.write(AZURE_ENV, "{}\n")
        self.write(Path(".github/ci/images.yaml"), """registry: stock.example.invalid
services:
  api: {}
  worker:
    images:
      main: {}
      sidecar: {tag_path: sidecar.image.tag}
  unlocked: {}
""")
        self.command([sys.executable, ".github/scripts/ci.py", "sync-lock", "--all"], check=True)

    def write(self, path: Path, text: str) -> Path:
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def chart(self, path, name, version, values, deps=()) -> None:
        metadata = {"apiVersion": "v2", "name": name, "version": version, "appVersion": "7.8.9"}
        if deps:
            metadata["dependencies"] = deps
        self.write(path / "Chart.yaml", yaml.safe_dump(metadata))
        # The comment makes byte-for-byte restoration distinguishable from a YAML round trip.
        self.write(path / "values.yaml", "# keep this comment\n" + yaml.safe_dump(values))

    def command(self, args, *, check=False):
        result = subprocess.run(
            args, cwd=self.root, env=self.env, timeout=60, text=True, check=False,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stdout)
        return result

    def build(self, *args):
        path = self.root / UMBRELLA / "values.yaml"
        original = path.read_bytes()
        result = self.command(["bash", BUILDER, UMBRELLA, *args])
        self.assertEqual(path.read_bytes(), original, result.stdout)
        return result

    def use_working_dependency(self):
        # The working chart has moved on, but the umbrella declaration and lock
        # still agree. Only an image-pinned package may take it by name alone.
        path = WORKER / "Chart.yaml"
        data = yaml.safe_load((self.root / path).read_text())
        data["version"] = "2.1.0"
        self.write(path, yaml.safe_dump(data))

    def expected_files(self):
        # Snapshot source inputs *before* building; don't bless mutations by
        # deriving expectations from a post-build tree or from another package.
        files = {}
        for path, prefix in (
            (UMBRELLA, "helx"),
            (API, "helx/charts/api"),
            (WORKER, "helx/charts/worker"),
            (HELPER, "helx/charts/worker/charts/helper"),
        ):
            for source in (self.root / path).rglob("*"):
                if source.is_file():
                    key = f"{prefix}/{source.relative_to(self.root / path)}"
                    files[key] = self.member_value(key, source.read_bytes())
        return files

    @staticmethod
    def member_value(name, content):
        # Helm can reorder metadata and rewrite formatting. Compare its meaning,
        # but preserve the actual bytes of non-YAML files and unrendered templates.
        if Path(name).name not in {"Chart.yaml", "Chart.lock", "values.yaml"}:
            return content
        data = yaml.safe_load(content)
        if Path(name).name == "Chart.lock":
            # sync-lock dates each fixture independently; Helm also rewrites UTC as Z.
            del data["generated"]
        return data

    def assert_package(self, args, version, *, worker=False, api=False, registry=False):
        expected = self.expected_files()
        expected["helx/Chart.yaml"]["version"] = version
        values = expected["helx/values.yaml"]
        if api:
            values["api"]["image"]["tag"] = TAG
        if worker:
            values["worker"]["image"]["tag"] = TAG
            values["worker"]["sidecar"] = {"image": {"tag": TAG}}
        if registry:
            values["worker"]["image"]["repository"] = f"{REGISTRY}/worker/main"
            values["worker"]["sidecar"]["image"]["repository"] = f"{REGISTRY}/worker/sidecar"

        result = self.build(*args)
        self.assertEqual(result.returncode, 0, result.stdout)
        filename = f"helx-{version}.tgz"
        if "GITHUB_OUTPUT" in self.env:
            outputs = dict(line.split("=", 1) for line in self.outputs.read_text().splitlines())
            self.assertEqual(outputs["chart-name"], "helx")
            self.assertEqual(outputs["chart-version"], version)
            package = Path(outputs["package"])
            self.assertEqual(package.name, filename)
        else:
            package = self.dist / filename
            self.assertIn(str(package), result.stdout.splitlines())
        if "CHART_PACKAGE_DIR" in self.env:
            self.assertEqual(package.parent, self.dist)
            self.assertEqual((self.dist / ".helx-chart.path").read_text(), f"{package}\n")
        self.assertIn("lint", (self.root / "helm-calls").read_text().splitlines())
        with tarfile.open(package) as archive:
            self.assertCountEqual([m.name for m in archive.getmembers() if m.isfile()], expected)
            for name, value in expected.items():
                with self.subTest(member=name):
                    member = archive.extractfile(name)
                    assert member is not None  # checked isfile() above
                    self.assertEqual(self.member_value(name, member.read()), value)

    def test_plain(self):
        self.assert_package([], VERSION)

    def test_plain_never_substitutes_a_mismatched_working_version(self):
        self.use_working_dependency()
        result = self.build()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("offline fixture blocked: helm pull", result.stdout)
        self.assertIn("--version 2.0.0", result.stdout)

    def test_local_repoints_only_selected_variants(self):
        self.use_working_dependency()
        del self.env["GITHUB_OUTPUT"]  # A local caller only has stdout and the pointer.
        self.assert_package(["--local-images", TAG, "worker", REGISTRY], VERSION + "-local",
                            worker=True, registry=True)

    def test_local_all_pins_what_develop_pins_with_a_local_version(self):
        # images.yaml also lists 'unlocked', which the umbrella does not deploy.
        # 'all' skips it, as --develop-images does, instead of rejecting it.
        self.use_working_dependency()
        self.assert_package(["--local-images", TAG, "all"], VERSION + "-local",
                            api=True, worker=True)

    def test_local_named_list_rejects_an_image_the_umbrella_does_not_deploy(self):
        result = self.build("--local-images", TAG, "api unlocked worker")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Not an umbrella dependency", result.stdout)
        self.assertIn("unlocked", result.stdout)
        self.assertEqual(list(self.dist.glob("*.tgz")), [])

    def test_develop_pins_every_locked_image_not_every_inventory_entry(self):
        self.use_working_dependency()
        del self.env["CHART_PACKAGE_DIR"]  # Actions consume package= without a local dist directory.
        self.assert_package(["--develop-images", TAG], VERSION + "-develop", api=True, worker=True)

    def test_failed_candidate_restores_values_and_leaves_last_pointer(self):
        self.write(AZURE_ENV, "denyCandidate: true\n")
        pointer = self.write(self.dist / ".helx-chart.path", "previous-package.tgz\n")
        result = self.build("--local-images", TAG, "worker")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("azure/probe", result.stdout)
        self.assertIn("Pod/probe", result.stdout)
        self.assertEqual(pointer.read_text(), "previous-package.tgz\n")
        self.assertFalse(self.outputs.exists())
        self.assertEqual(list(self.dist.glob("*.tgz")), [])


if __name__ == "__main__":
    unittest.main()
