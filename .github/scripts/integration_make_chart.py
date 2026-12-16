"""Exercise the root Make recipes without a registry, Git remote, cluster, or venv setup."""

import json
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
UMBRELLA = "deploy/helm/helx-chart"
GHCR = "oci://ghcr.io/helxplatform/helm-charts/helx"
RETIRED = (
    "CHANNEL", "CHART_CHANNEL", "CHART_CHANNEL_COMMIT",
    "CHART_CHANNEL_SERVICES", "CHART_IMAGE_TAG", "CHART_IMAGE_REGISTRY",
)


class MakeChartTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="make chart ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        (self.root / "Makefile").symlink_to(ROOT / "Makefile")
        (self.bin / "python").symlink_to(sys.executable)
        # Allow only the filesystem/text utilities the recipes need. In particular,
        # neither a developer's real helm/kubectl nor any network client is on PATH.
        for name in ("make", "bash", "cat", "cut", "sort", "rm", "awk", "echo"):
            (self.bin / name).symlink_to(shutil.which(name))
        self.log = self.root / "calls.jsonl"
        self.write(f"{UMBRELLA}/Chart.yaml", "version: 9.0.0\n")
        self.write("cached-develop.yaml", "version: 5.1.7\n")
        self.write("deploy/local-dev/local-values-files.env", "# local settings\nbase.yaml\n")
        help_awk = Path("deploy/local-dev/make-help.awk")
        (self.root / help_awk).symlink_to(ROOT / help_awk)
        self.write("base.yaml", "{}\n")
        # Not executable: the Makefile must invoke the builder through bash.
        self.write("builder.sh", 'exec record-build "${CHART_PACKAGE_DIR-}" "$@"\n')
        self.stub("record-build", 'sys.exit(Path("build-fails").exists())')
        self.stub("git", f'''
            if args == ["rev-parse", "--short=7", "HEAD"]:
                print("abcdef0")
            elif args in (["fetch", "--quiet", "origin", "main"], ["fetch", "--quiet", "origin", "develop"]):
                sys.exit(Path("fetch-fails").exists())
            elif args == ["show", "origin/develop:{UMBRELLA}/Chart.yaml"]:
                print(Path("cached-develop.yaml").read_text(), end="")
            else:
                sys.exit(f"unexpected git call: {{args}}")
        ''')
        self.stub("ci.py", f'''
            if args == ["image-plan"]:
                if Path("inventory-fails").exists():
                    sys.exit(1)
                # Two variants of one component must not produce two component names.
                print("user-mutator\\twebhook\\nui\\thelx-ui\\nuser-mutator\\tsidecar")
            elif args[:2] == ["unreleased-images", "--pinned"]:
                sys.exit(Path("advisory-fails").exists())
            elif args == ["candidate-version"] or (len(args) == 3 and args[:2] == ["candidate-version", "--chart-dir"]):
                chart = Path(args[2] if len(args) == 3 else "{UMBRELLA}") / "Chart.yaml"
                print(chart.read_text().split(": ")[1].strip() + "-develop")
            else:
                sys.exit(f"unexpected ci.py call: {{args}}")
        ''')
        self.stub("kubectl", '''
            if args == ["config", "current-context"]:
                print("fixture-context")
            elif args == ["config", "view", "--minify", "--output", "jsonpath={..namespace}"]:
                if not Path("no-namespace").exists():
                    print("context-ns")
            else:
                sys.exit(f"unexpected kubectl call: {args}")
        ''')
        self.stub("mktemp", '''
            import tempfile
            assert args == ["-d"]
            print(tempfile.mkdtemp(dir=Path.cwd()))
        ''')
        self.stub("helm", "")

    def write(self, path, contents):
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents)
        return path

    def stub(self, name, body):
        header = "#!/usr/bin/env python\n" + textwrap.dedent('''\
            import json, sys
            from pathlib import Path
            args = sys.argv[1:]
            with Path("calls.jsonl").open("a") as log:
                print(json.dumps([Path(sys.argv[0]).name, *args]), file=log)
        ''')
        self.write(self.bin / name, header + textwrap.dedent(body)).chmod(0o755)

    def make(self, *args, ok=True, env=None):
        self.log.write_text("")
        result = subprocess.run(
            ["make", "--no-print-directory", "PYTHON=bin/python", "BUILD_CHART=builder.sh",
             "CI_SCRIPT=bin/ci.py", *args],
            cwd=self.root, env={"HOME": str(self.root), "TMPDIR": str(self.root),
                                "PATH": str(self.bin), "HELP_WIDTH": "80", **(env or {})},
            start_new_session=True, stdin=subprocess.DEVNULL, timeout=10,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(result.returncode == 0, ok, result.stdout)
        return result.stdout

    def calls(self, name=None):
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return calls if name is None else [args for tool, *args in calls if tool == name]

    def test_plain_build_ignores_tag_and_checks_all_unpinned_images(self):
        for args in ([], ["TAG=unused"], ["TAG="]):
            with self.subTest(args=args):
                self.make("build-helx-chart", *args)
                self.assertEqual(self.calls(), [
                    ["record-build", "dist/charts", UMBRELLA],
                    ["git", "fetch", "--quiet", "origin", "main"],
                    ["ci.py", "unreleased-images", "--pinned", ""],
                ])

    def test_selected_builds_pass_literal_tag_and_one_component_list(self):
        # SERVICES=all reaches the builder unexpanded, so it pins what the develop
        # candidate pins; the advisory still gets the expanded component list.
        for args, tag, selection, components, registry in (
            (["SERVICES=ui", "TAG=test-login"], "test-login", "ui", "ui", []),
            (["SERVICES=user-mutator ui"], "test-abcdef0", "user-mutator ui", "user-mutator ui", []),
            (["SERVICES=all", "TAG=develop-b27f1fa", "IMAGE_REGISTRY=images.invalid/team"],
             "develop-b27f1fa", "all", "ui user-mutator", ["images.invalid/team"]),
        ):
            with self.subTest(args=args):
                self.make("build-helx-chart", "CHART_DIST=custom dist", *args)
                self.assertEqual(self.calls()[-3:], [
                    ["record-build", "custom dist", UMBRELLA, "--local-images", tag, selection, *registry],
                    ["git", "fetch", "--quiet", "origin", "main"],
                    ["ci.py", "unreleased-images", "--pinned", components],
                ])

    def test_invalid_selections_fail_before_packaging(self):
        for args, hint in (
            (["SERVICES=ui", "TAG="], "omit TAG for the local default"),
            (["IMAGE_REGISTRY=images.invalid/team"], "SERVICES="),
            (["SERVICES=all ui"], "remove the other names"),
        ):
            with self.subTest(args=args):
                self.assertIn(hint, self.make("build-helx-chart", *args, ok=False))
                self.assertFalse(self.calls("record-build"))
                self.assertNotIn(["fetch", "--quiet", "origin", "main"], self.calls("git"))

    def test_failed_inventory_cannot_turn_all_into_a_plain_build(self):
        self.write("inventory-fails", "")
        self.make("build-helx-chart", "SERVICES=all", "TAG=selected", ok=False)
        self.assertEqual(self.calls(), [["ci.py", "image-plan"]])

    def test_advisory_only_after_success_and_never_fatal(self):
        failure = self.write("build-fails", "")
        self.make("build-helx-chart", ok=False)
        self.assertEqual(self.calls(), [["record-build", "dist/charts", UMBRELLA]])
        failure.unlink()
        self.write("fetch-fails", "")
        self.write("advisory-fails", "")
        output = self.make("build-helx-chart")
        self.assertIn("could not fetch origin main", output)
        self.assertIn("could not check for unreleased images", output)

    def test_retired_settings_are_rejected_even_when_empty(self):
        for target, hint in (("build-helx-chart", "SERVICES=all TAG=develop-"),
                             ("candidate-version", "develop"),
                             ("helm-deploy-from-ghcr", "CHART_VERSION="),
                             ("helm-deploy-from-local", "retired")):
            for name in RETIRED:
                for args, env in (([f"{name}="], {}), ([], {name: ""}), ([], {name: "develop"})):
                    with self.subTest(target=target, name=name, args=args, env=env):
                        output = self.make(target, *args, env=env, ok=False)
                        self.assertIn(name, output)
                        self.assertIn(hint, output)
                        self.assertFalse(self.calls())

    def test_retired_exports_do_not_block_help_or_unrelated_service_work(self):
        env = dict.fromkeys(RETIRED, "old")
        self.make("help", env=env)
        self.write("services/ui/chart/Chart.yaml", "version: 1.0.0\n")
        self.make("build-chart", "SERVICE=ui", env=env)
        self.assertEqual(self.calls("record-build"), [["", "services/ui/chart"]])

    def test_candidate_prediction_uses_checkout_without_fetch(self):
        self.assertEqual(self.make("candidate-version").strip(), "9.0.0-develop")
        self.assertEqual(self.calls(), [["ci.py", "candidate-version"]])

    def test_default_ghcr_deploy_uses_origin_develop_even_when_fetch_fails(self):
        for failed in (False, True):
            with self.subTest(failed=failed):
                if failed:
                    self.write("fetch-fails", "")
                output = self.make("helm-deploy-from-ghcr", "ASSUME_YES=1")
                self.assertEqual("could not fetch origin develop" in output, failed)
                self.assertEqual(self.calls("git"), [
                    ["fetch", "--quiet", "origin", "develop"],
                    ["show", f"origin/develop:{UMBRELLA}/Chart.yaml"],
                ])
                self.assertEqual(self.calls("helm"), [[
                    "upgrade", "--install", "helx", GHCR, "--version", "5.1.7-develop",
                    "--namespace", "context-ns", "--values", "base.yaml",
                ]])

    def test_missing_ref_stops_ghcr_instead_of_using_checkout(self):
        (self.root / "cached-develop.yaml").unlink()
        self.write("fetch-fails", "")
        output = self.make("helm-deploy-from-ghcr", "ASSUME_YES=1", ok=False)
        self.assertIn("CHART_VERSION=<version>", output)
        self.assertFalse(self.calls("helm"))

    def test_exact_version_bypasses_branch_and_respects_deploy_options(self):
        self.write("my-list", "site settings.yaml\n")
        self.write("site settings.yaml", "{}\n")
        for version in ("5.1.7", "5.1.7-qa"):
            with self.subTest(version=version):
                self.make("helm-deploy-from-ghcr", f"CHART_VERSION={version}",
                          "CHART_REGISTRY=oci://charts.invalid/team", "RELEASE=my-release",
                          "NAMESPACE=my-ns", "LOCAL_VALUES_FILE=my-list", "VALUES=a.yaml b.yaml",
                          "HELM_FLAGS=--dry-run --debug", "ASSUME_YES=1")
                self.assertFalse(self.calls("git"))
                self.assertFalse(self.calls("ci.py"))
                self.assertEqual(self.calls("helm"), [[
                    "upgrade", "--install", "my-release", "oci://charts.invalid/team/helx",
                    "--version", version, "--namespace", "my-ns", "--values", "site settings.yaml",
                    "--values", "a.yaml", "--values", "b.yaml", "--dry-run", "--debug",
                ]])

    def test_local_deploy_uses_only_the_pointer(self):
        dist = "my packages"
        archive = f"{dist}/old release.tgz"
        self.write(archive, "")
        args = ["helm-deploy-from-local", f"CHART_DIST={dist}"]
        self.assertIn("No packaged umbrella chart", self.make(*args, ok=False))
        self.assertFalse(self.calls())  # An archive in the directory is not enough.
        self.write(f"{dist}/.helx-chart.path", archive + "\n")
        self.make(*args)  # With valid values a local install requires no confirmation.
        self.assertFalse(self.calls("git"))
        self.assertFalse(self.calls("ci.py"))
        self.assertEqual(self.calls("helm"), [[
            "upgrade", "--install", "helx", archive, "--namespace", "context-ns", "--values", "base.yaml",
        ]])
        (self.root / archive).unlink()
        self.assertIn("no longer exists", self.make(*args, ok=False))
        self.assertFalse(self.calls())

    def test_deploy_still_requires_namespace_and_ghcr_confirmation(self):
        args = ["helm-deploy-from-ghcr", "CHART_VERSION=5.1.7"]
        self.assertIn("No terminal to ask on", self.make(*args, ok=False))
        self.assertFalse(self.calls("helm"))
        self.write("no-namespace", "")
        self.assertIn("No namespace to deploy into", self.make(*args, "ASSUME_YES=1", ok=False))
        self.assertFalse(self.calls("helm"))


if __name__ == "__main__":
    unittest.main()
