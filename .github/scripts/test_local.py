from __future__ import annotations

import ast
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from collections.abc import Generator
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import patch

import ci
import local

SCRIPT = Path(__file__).with_name("local.py")

REPO = SCRIPT.resolve().parents[2]
MAKEFILE = REPO / "Makefile"
UMBRELLA = "deploy/helm/helx-chart"
IMAGES = (
    # name, component, repository, tag_path
    ("api", "api", "api", None),
    ("worker", "worker", "worker", None),
    ("worker-sidecar", "worker", "worker/sidecar", "sidecar.image.tag"),
)

_GIT_ENVIRONMENT = patch.dict(os.environ)


def setUpModule() -> None:
    # Under the pre-push hook git exports GIT_DIR and friends for the real
    # repository, and every git process inherits them, so "git init" in a
    # temporary directory would reinitialise the real one. Clear what git
    # itself clears before running in another repository.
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


@contextlib.contextmanager
def captured_stderr() -> Generator[io.StringIO, None, None]:
    buffer = io.StringIO()
    with contextlib.redirect_stderr(buffer):
        yield buffer


def bash_array(script: str, name: str) -> list[str]:
    """Eval script in bash, as a Make recipe does, and return one array."""
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            f'set -euo pipefail; eval "$1"; printf "%s\\0" "${{{name}[@]}}"',
            "bash",
            script,
        ],
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.split("\0")[:-1]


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
    ) -> Path:
        app = f'appVersion: "{app_version}"\n' if app_version is not None else ""
        return self.write(
            f"{directory}/Chart.yaml",
            f"apiVersion: v2\nname: {name}\nversion: {version}\n{app}{dependencies}",
        )

    def write_images(
        self, relative: str = ".github/ci/images.yaml", images=IMAGES
    ) -> Path:
        return self.write(
            relative,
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
                        for name, component, repository, tag_path in images
                    ],
                }
            ),
        )


class GitFixtureTest(TempTreeTest):
    """Build a class's fixture repository once, then copy it into each test."""

    fixture_attributes: tuple[str, ...] = ()
    _snapshot: ClassVar[tempfile.TemporaryDirectory | None] = None
    _state: ClassVar[dict[str, Any]] = {}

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
            shutil.copytree(
                cls._snapshot.name, self.root, symlinks=True, dirs_exist_ok=True
            )
            for name, value in cls._state.items():
                setattr(self, name, value)

    def build_fixture(self) -> None:
        raise NotImplementedError

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-c", "user.email=ci@example.invalid", "-c", "user.name=ci", *args],
            cwd=self.root,
            text=True,
            capture_output=True,
            check=True,
        )

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD").stdout.strip()

    def add_origin(self) -> None:
        # Inside the tree, so each test's copy has its own; the relative URL
        # keeps working in every copy because git runs from the tree's root.
        self.git("init", "-q", "--bare", ".origin.git")
        with (self.root / ".git/info/exclude").open("a", encoding="utf-8") as exclude:
            exclude.write(".origin.git/\n")
        self.git("remote", "add", "origin", "./.origin.git")

    def break_origin(self) -> None:
        self.git("remote", "set-url", "origin", "./missing.git")


class ServicesTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.write_images()

    def test_all_stands_for_every_component_once(self) -> None:
        # worker builds two images, which must not make it two components.
        self.assertEqual(local.expand_services(self.root, "all"), ["api", "worker"])
        self.assertEqual(local.expand_services(self.root, " all "), ["api", "worker"])

    def test_names_pass_through_in_order_without_a_lookup(self) -> None:
        self.assertEqual(
            local.expand_services(self.root, " worker  api "), ["worker", "api"]
        )
        self.assertEqual(local.expand_services(self.root, "nope"), ["nope"])
        self.assertEqual(local.expand_services(self.root, ""), [])

    def test_all_cannot_be_mixed_with_names(self) -> None:
        hint = "SERVICES=all already covers every service; remove the other names."
        checks = (
            lambda selection: local.expand_services(self.root, selection),
            lambda selection: local.require_services(
                self.root, "build-helx-images", selection
            ),
            lambda selection: local.chart_plan(self.root, UMBRELLA, selection, "t", ""),
        )
        for services in ("all ui", "ui all", "all all"):
            with self.subTest(services=services):
                for check in checks:
                    with self.assertRaises(local.LocalError) as raised:
                        check(services)
                    self.assertEqual(str(raised.exception), hint)

    def test_image_targets_require_services_and_list_them(self) -> None:
        for services in ("", "   "):
            with self.subTest(services=services):
                with self.assertRaises(local.LocalError) as raised:
                    local.require_services(self.root, "push-helx-images", services)
                self.assertEqual(
                    str(raised.exception),
                    'SERVICES is required, for example: make push-helx-images SERVICES="user-mutator ui"\n'
                    "Use SERVICES=all for every service listed below.\n"
                    "Services that produce images:\n"
                    "  api\n"
                    "  worker",
                )
        self.assertEqual(
            local.require_services(self.root, "t", "all"), ["api", "worker"]
        )
        self.assertEqual(local.require_services(self.root, "t", "worker"), ["worker"])

    def test_a_broken_inventory_is_an_error_not_an_empty_selection(self) -> None:
        (self.root / ".github/ci/images.yaml").unlink()
        with self.assertRaisesRegex(ci.CIError, "Image configuration does not exist"):
            local.expand_services(self.root, "all")

    def test_no_component_is_named_all(self) -> None:
        # A service literally called 'all' would be unreachable: SERVICES=all
        # always means every service.
        components = local.image_components(REPO)
        self.assertTrue(components)
        self.assertNotIn("all", components)


class ImagePlanTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.config = self.write_images("images.yaml")

    def test_plan_lists_every_variant_of_a_service(self) -> None:
        plan = local.image_plan(self.root, ["worker"], config_path=self.config)
        self.assertEqual(
            [(item["name"], item["reference"]) for item in plan],
            [
                ("worker", f"{ci.REGISTRY}/worker"),
                ("worker-sidecar", f"{ci.REGISTRY}/worker/sidecar"),
            ],
        )

    def test_plan_without_a_filter_returns_everything(self) -> None:
        plan = local.image_plan(self.root, None, config_path=self.config)
        self.assertEqual(
            [item["name"] for item in plan], ["api", "worker", "worker-sidecar"]
        )

    def test_plan_rejects_an_unknown_service(self) -> None:
        with self.assertRaisesRegex(ci.CIError, "No image is configured for: nope"):
            local.image_plan(self.root, ["nope"], config_path=self.config)

    def test_a_custom_registry_replaces_the_configured_one(self) -> None:
        with captured_stderr():
            plan = local.image_plan(
                self.root,
                ["worker"],
                config_path=self.config,
                registry="myregistry.example.org/helx",
            )
        self.assertEqual(
            [item["reference"] for item in plan],
            [
                "myregistry.example.org/helx/worker",
                "myregistry.example.org/helx/worker/sidecar",
            ],
        )


class ImagePlanContractTests(TempTreeTest):
    # The Makefile reads image-plan positionally, so the column order is a
    # contract: reordering the printed fields would keep every other test green
    # while making the Makefile push to the wrong image reference.

    COLUMNS = ("component", "name", "reference", "context", "dockerfile")

    def setUp(self) -> None:
        super().setUp()
        self.write_chart("services/api/chart", name="api", app_version="1.0.0")
        self.write("services/api/Dockerfile", "FROM scratch\n")
        self.write_images(images=(("api", "api", "renamed-api", None),))

    def run_cli(self, *argv: str) -> list[list[str]]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), captured_stderr() as errors:
            self.assertEqual(local.main(list(argv), root=self.root), 0)
        self.stderr = errors.getvalue()
        return [line.split("\t") for line in buffer.getvalue().splitlines() if line]

    def test_cli_emits_the_documented_columns_in_order(self) -> None:
        self.assertEqual(local.IMAGE_PLAN_COLUMNS, self.COLUMNS)
        rows = self.run_cli("image-plan", "--target=t", "--services=all")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(len(row), len(self.COLUMNS))
        plan = local.image_plan(self.root, None)
        self.assertEqual(
            rows, [[str(item[column]) for column in self.COLUMNS] for item in plan]
        )

    def test_reference_is_registry_plus_repository_not_the_service_name(self) -> None:
        # The 'ui' service publishes 'helx-ui', so the reference cannot be derived
        # from the service name in shell; it has to come from this column.
        (row,) = self.run_cli("image-plan", "--target=t", "--services=api")
        self.assertEqual(
            row[self.COLUMNS.index("reference")], f"{ci.REGISTRY}/renamed-api"
        )

    def test_cli_registry_flag_replaces_the_reference_prefix(self) -> None:
        (row,) = self.run_cli(
            "image-plan",
            "--target=t",
            "--services=api",
            "--registry=https://reg.example.org/team/",
        )
        self.assertEqual(
            row[self.COLUMNS.index("reference")], "reg.example.org/team/renamed-api"
        )
        # The missing-project warning must stay on stderr: the Makefile reads
        # this plan from stdout, and a stray line would be parsed as an image.
        self.assertIn("::warning::", self.stderr)

    def test_a_blank_registry_means_the_configured_one(self) -> None:
        # Make always passes --registry; an unset IMAGE_REGISTRY arrives empty.
        for registry in ("", "  "):
            with self.subTest(registry=registry):
                (row,) = self.run_cli(
                    "image-plan",
                    "--target=t",
                    "--services=api",
                    f"--registry={registry}",
                )
                self.assertEqual(
                    row[self.COLUMNS.index("reference")], f"{ci.REGISTRY}/renamed-api"
                )
                self.assertEqual(self.stderr, "")

    def test_errors_go_to_stderr_with_nothing_on_stdout(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr() as errors:
            self.assertEqual(
                local.main(
                    ["image-plan", "--target=t", "--services=nope"], root=self.root
                ),
                1,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("::error::No image is configured for: nope", errors.getvalue())

    def test_makefile_read_order_matches_the_cli(self) -> None:
        found = re.findall(
            r"read -r ([a-z_ ]+?)\s*;", MAKEFILE.read_text(encoding="utf-8")
        )
        self.assertTrue(found, "no 'read -r' consumer found in the Makefile")
        for names in found:
            self.assertEqual(tuple(names.split()), self.COLUMNS)

    def test_every_makefile_image_plan_takes_the_shared_flags(self) -> None:
        # build, load, and push must agree on the services and the registry, or
        # one of them silently operates on images the others never touched.
        text = MAKEFILE.read_text(encoding="utf-8")
        self.assertRegex(
            text,
            r'(?m)^IMAGE_PLAN_FLAGS\s*= --services="\$\(SERVICES\)" --registry="\$\(IMAGE_REGISTRY\)"$',
        )
        calls = re.findall(r"\$\(LOCAL_SCRIPT\) image-plan([^;\\\n]*)", text)
        self.assertEqual(len(calls), 3, calls)
        for flags in calls:
            self.assertEqual(flags.split(), ["--target=$@", "$(IMAGE_PLAN_FLAGS))"])
        self.assertNotIn("$(CI_SCRIPT) image-plan", text)


class ChartPlanTests(TempTreeTest):
    def setUp(self) -> None:
        super().setUp()
        self.write_images()

    def plan(self, services: str = "", tag: str | None = None, registry: str = ""):
        return local.chart_plan(self.root, UMBRELLA, services, tag, registry)

    def test_a_plain_build_ignores_tag(self) -> None:
        for tag in (None, "unused", ""):
            with self.subTest(tag=tag):
                self.assertEqual(self.plan(tag=tag), ([UMBRELLA], None))

    def test_selected_builds_pass_the_literal_tag_and_one_selection(self) -> None:
        # SERVICES=all reaches the builder unexpanded, so it pins exactly what
        # the develop candidate pins.
        cases = (
            (
                "ui",
                "test-login",
                "",
                [UMBRELLA, "--local-images", "test-login", "ui"],
                "Pinning ui to test-login; every other image keeps its chart defaults",
            ),
            (
                " user-mutator  ui ",
                "test-abcdef0",
                "",
                [UMBRELLA, "--local-images", "test-abcdef0", "user-mutator ui"],
                "Pinning user-mutator ui to test-abcdef0; every other image keeps its chart defaults",
            ),
            (
                "all",
                "develop-b27f1fa",
                "images.invalid/team",
                [
                    UMBRELLA,
                    "--local-images",
                    "develop-b27f1fa",
                    "all",
                    "images.invalid/team",
                ],
                (
                    "Pinning every image the umbrella depends on to develop-b27f1fa at images.invalid/team; "
                    "every other image keeps its chart defaults"
                ),
            ),
            (
                "ui",
                "t",
                "  ",
                [UMBRELLA, "--local-images", "t", "ui"],
                "Pinning ui to t; every other image keeps its chart defaults",
            ),
        )
        for services, tag, registry, arguments, message in cases:
            with self.subTest(services=services, registry=registry):
                self.assertEqual(
                    self.plan(services, tag, registry), (arguments, message)
                )

    def test_invalid_selections_fail_before_packaging(self) -> None:
        for services, tag, registry, hint in (
            (
                "ui",
                "",
                "",
                "TAG is empty: omit TAG for the local default, or specify the tag you built.",
            ),
            ("ui", None, "", "TAG is empty"),
            (
                "",
                None,
                "images.invalid/team",
                "IMAGE_REGISTRY only reaches the chart through an image pin",
            ),
            (
                "",
                None,
                "  ",
                "IMAGE_REGISTRY only reaches the chart through an image pin",
            ),
            ("all ui", "t", "", "remove the other names"),
        ):
            with (
                self.subTest(services=services, tag=tag, registry=registry),
                self.assertRaisesRegex(local.LocalError, re.escape(hint)),
            ):
                self.plan(services, tag, registry)

    def test_the_registry_error_says_how_to_pin(self) -> None:
        with self.assertRaises(local.LocalError) as raised:
            self.plan(registry="images.invalid/team")
        self.assertEqual(
            str(raised.exception),
            "IMAGE_REGISTRY only reaches the chart through an image pin, and\n"
            'nothing is pinned here. Add SERVICES="a b" for the services you\n'
            "pushed, or SERVICES=all if that was all of them.",
        )

    def test_a_failed_inventory_cannot_turn_all_into_a_plain_build(self) -> None:
        (self.root / ".github/ci/images.yaml").write_text(
            "registry: [\n", encoding="utf-8"
        )
        with self.assertRaisesRegex(ci.CIError, "Could not parse YAML"):
            self.plan("all", "selected")
        # Names do not need the inventory; the builder checks them.
        self.assertEqual(
            self.plan("ui", "t")[0], [UMBRELLA, "--local-images", "t", "ui"]
        )

    def test_all_must_resolve_to_some_component(self) -> None:
        with (
            patch.object(local, "image_components", return_value=[]),
            self.assertRaisesRegex(
                local.LocalError,
                "^No image components resolved for SERVICES=all.$",
            ),
        ):
            self.plan("all", "t")

    def test_cli_prints_the_message_on_stderr_and_arguments_for_bash(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr() as errors:
            status = local.main(
                [
                    "chart-plan",
                    "--chart-dir=my charts/helx",
                    "--services=ui",
                    "--tag=-odd",
                    "--registry=",
                ],
                root=self.root,
            )
        self.assertEqual(status, 0)
        self.assertEqual(
            errors.getvalue(),
            "Pinning ui to -odd; every other image keeps its chart defaults\n",
        )
        self.assertEqual(
            bash_array(stdout.getvalue(), "builder_args"),
            ["my charts/helx", "--local-images", "-odd", "ui"],
        )

    def test_cli_errors_print_verbatim(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr() as errors:
            self.assertEqual(
                local.main(["chart-plan", "--services=ui", "--tag="], root=self.root),
                1,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(
            errors.getvalue(),
            "TAG is empty: omit TAG for the local default, or specify the tag you built.\n",
        )


class UnreleasedImageFixture(GitFixtureTest):
    def write_umbrella(self, *, api: str = "1.0.0", worker: str = "2.0.0") -> None:
        """Pin both charts in the umbrella's Chart.yaml and its matching lock."""
        dependencies = "dependencies:\n" + "".join(
            f"  - name: {name}\n    version: {version}\n"
            "    repository: oci://example.invalid/charts\n"
            for name, version in (("api", api), ("worker", worker))
        )
        self.write_chart(
            UMBRELLA, name="helx", version="4.6.2", dependencies=dependencies
        )
        self.write(f"{UMBRELLA}/Chart.lock", dependencies)

    def set_chart(
        self,
        component: str,
        version: str,
        app_version: str,
        *,
        values: str | None = None,
    ) -> None:
        self.write_chart(
            f"services/{component}/chart",
            name=component,
            version=version,
            app_version=app_version,
        )
        if values is not None:
            self.write(f"services/{component}/chart/values.yaml", values)

    def build_charts(self) -> None:
        self.write_images("images.yaml")
        self.write_umbrella()
        self.write(
            f"{UMBRELLA}/values.yaml",
            "api:\n  enabled: true\nworker:\n  enabled: true\n",
        )
        self.set_chart("api", "1.0.0", "1.0.0", values='image:\n  tag: ""\n')


class UnreleasedImageTests(UnreleasedImageFixture):
    # History: "early" has only api 1.0.0; "released" (what main has published)
    # adds worker 2.0.0, which owns two images. The working tree starts there.

    def build_fixture(self) -> None:
        self.build_charts()
        self.commit("api 1.0.0")
        self.git("branch", "early")
        self.set_chart(
            "worker",
            "2.0.0",
            "2.0.0",
            values='image:\n  tag: ""\nsidecar:\n  image:\n    tag: ""\n',
        )
        self.commit("worker 2.0.0")
        self.git("branch", "released")

    def unreleased(
        self, pinned: list[str] | None = None, release_ref: str = "released"
    ) -> list[tuple[dict[str, Any], str, str | None]]:
        return local.unreleased_images(
            self.root,
            pinned,
            release_ref=release_ref,
            config_path=self.root / "images.yaml",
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
                f"{UMBRELLA}/values.yaml",
                "api:\n  image:\n    tag: custom\nworker:\n  enabled: true\n",
            )
            self.assertEqual(self.found(), [])
        self.write(f"{UMBRELLA}/values.yaml", "api:\n  enabled: true\n")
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
        text = local.unreleased_images_warning(
            self.unreleased(release_ref="early"), "early"
        )
        self.assertIn(f"{ci.REGISTRY}/api:v1.1.0  (early has appVersion 1.0.0)", text)
        self.assertIn(f"{ci.REGISTRY}/worker/sidecar:v2.0.0  (not on early yet)", text)
        self.assertIn(
            'HELM_FLAGS="--set api.image.tag=develop-<short-sha> '
            "--set worker.image.tag=develop-<short-sha> "
            '--set worker.sidecar.image.tag=develop-<short-sha>"',
            text,
        )


class UnreleasedImagesCommandTests(UnreleasedImageFixture):
    # origin's main has released api 1.1.0, but the cached origin/main still
    # says 1.0.0. The working tree is a local build of api 1.1.0.

    fixture_attributes = ("stale",)

    def build_fixture(self) -> None:
        self.build_charts()
        self.write_images()
        self.set_chart(
            "worker",
            "2.0.0",
            "2.0.0",
            values='image:\n  tag: ""\nsidecar:\n  image:\n    tag: ""\n',
        )
        self.stale = self.commit("api 1.0.0")
        self.add_origin()
        self.git("push", "-q", "origin", "HEAD:main")
        self.set_chart("api", "1.0.1", "1.1.0")
        self.write_umbrella(api="1.0.1")
        self.commit("api 1.1.0")
        self.git("push", "-q", "origin", "HEAD:main")
        self.git("update-ref", "refs/remotes/origin/main", self.stale)
        self.git("reset", "-q", "--soft", self.stale)

    def run_cli(self, *argv: str) -> str:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr() as errors:
            self.assertEqual(
                local.main(["unreleased-images", *argv], root=self.root), 0
            )
        self.assertEqual(stdout.getvalue(), "")
        return errors.getvalue()

    def test_origin_main_is_fetched_before_judging(self) -> None:
        self.assertEqual(self.run_cli(), "")

    def test_a_failed_fetch_warns_and_judges_the_cached_ref(self) -> None:
        self.break_origin()
        errors = self.run_cli()
        self.assertTrue(
            errors.startswith(
                "warning: could not fetch origin main; what counts as released may be stale.\n"
            ),
            errors,
        )
        self.assertIn(
            f"{ci.REGISTRY}/api:v1.1.0  (origin/main has appVersion 1.0.0)", errors
        )

    def test_all_pins_every_service(self) -> None:
        self.break_origin()
        errors = self.run_cli("--pinned=all")
        self.assertNotIn("ErrImagePull", errors)

    def test_a_missing_release_ref_is_an_error(self) -> None:
        self.break_origin()
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr() as errors:
            self.assertEqual(local.main(["unreleased-images"], root=self.root), 1)
        self.assertIn(
            "::error::Release ref 'origin/main' is not available", errors.getvalue()
        )


class ValuesFilesTests(TempTreeTest):
    LIST = "deploy/local-dev/local-values-files.env"

    def test_a_missing_list_warns_once_and_explains_the_file(self) -> None:
        self.assertEqual(
            local.values_files(self.root, self.LIST),
            (
                [],
                [
                    (
                        f"WARNING: no local values file at {self.LIST}.\n"
                        "         Create it there, with one values-file path per line,\n"
                        "         each relative to the repository root, for example:\n"
                        "           deploy/local-dev/my-cluster-values.yaml\n"
                        "           deploy/local-dev/my-secret-values.yaml\n"
                        "         It is gitignored, so it stays out of the repository."
                    )
                ],
            ),
        )

    def test_a_list_without_entries_warns_once(self) -> None:
        self.write(self.LIST, "# only a comment\n\n   \n\t# indented comment\n")
        self.assertEqual(
            local.values_files(self.root, self.LIST),
            (
                [],
                [
                    (
                        f"WARNING: {self.LIST} names no values files.\n"
                        "         Add one values-file path per line, each relative to the\n"
                        "         repository root; blank lines and # comments are ignored."
                    )
                ],
            ),
        )

    def test_entries_are_trimmed_and_missing_files_warned_by_line(self) -> None:
        self.write("base.yaml")
        self.write("site settings.yaml")
        self.write(
            self.LIST,
            "# local settings\n  base.yaml\t\n\ngone.yaml\nsite settings.yaml",
        )
        self.assertEqual(
            local.values_files(self.root, self.LIST),
            (
                ["base.yaml", "site settings.yaml"],
                [
                    (
                        f"WARNING: {self.LIST} line 4 names gone.yaml, which does not exist.\n"
                        "         That file's values will not reach this release."
                    )
                ],
            ),
        )

    def test_only_a_leading_tilde_is_expanded(self) -> None:
        home = self.root / "home"
        (home / "cfg").mkdir(parents=True)
        (home / "cfg/values.yaml").write_text("{}\n", encoding="utf-8")
        self.write(
            self.LIST,
            "~/cfg/values.yaml\n~\n~nobody/values.yaml\n$HOME/cfg/values.yaml\n",
        )
        with patch.dict(os.environ, {"HOME": str(home)}):
            files, warnings = local.values_files(self.root, self.LIST)
        self.assertEqual(files, [f"{home}/cfg/values.yaml"])
        # ~ is a directory, and the others are taken literally.
        self.assertEqual(
            [warning.splitlines()[0] for warning in warnings],
            [
                f"WARNING: {self.LIST} line 2 names {home}, which does not exist.",
                f"WARNING: {self.LIST} line 3 names ~nobody/values.yaml, which does not exist.",
                f"WARNING: {self.LIST} line 4 names $HOME/cfg/values.yaml, which does not exist.",
            ],
        )


class DeployTests(TempTreeTest):
    LIST = "my-list"

    def setUp(self) -> None:
        super().setUp()
        self.write("base.yaml", "{}\n")
        self.write(self.LIST, "base.yaml\n")

    def deploy(
        self, source: str = "local", **options: Any
    ) -> tuple[int, list[str], str]:
        settings: dict[str, Any] = {
            "target": f"helm-deploy-from-{source}",
            "release": "helx",
            "local_values_file": self.LIST,
            "context": "fixture-context",
            "context_namespace": "context-ns",
        }
        settings.update(options)
        out = io.StringIO()
        warnings, helm_args = local.deploy_plan(self.root, source, out=out, **settings)
        return warnings, helm_args, out.getvalue()

    def test_a_local_deploy_needs_the_pointer_and_its_archive(self) -> None:
        dist = "my packages"
        archive = f"{dist}/old release.tgz"
        self.write(archive)  # An archive in the directory is not enough.
        pointer = f"{dist}/.helx-chart.path"
        with self.assertRaises(local.LocalError) as raised:
            self.deploy(pointer=pointer)
        self.assertEqual(
            str(raised.exception),
            f"No packaged umbrella chart at {pointer}.\nRun: make build-helx-chart",
        )
        self.write(pointer, archive + "\n")
        warnings, helm_args, out = self.deploy(pointer=pointer)
        self.assertEqual(warnings, 0)
        self.assertEqual(
            helm_args,
            [
                "upgrade",
                "--install",
                "helx",
                archive,
                "--namespace",
                "context-ns",
                "--values",
                "base.yaml",
            ],
        )
        self.assertEqual(
            out,
            f"Deploying {archive}\n"
            "  release   helx\n"
            "  context   fixture-context\n"
            "  namespace context-ns\n"
            "  values    base.yaml\n",
        )
        (self.root / archive).unlink()
        with self.assertRaises(local.LocalError) as raised:
            self.deploy(pointer=pointer)
        self.assertEqual(
            str(raised.exception),
            f"{pointer} names {archive}, which no longer exists.\n"
            "Run: make build-helx-chart to package it again.",
        )

    def test_helm_arguments_keep_their_order(self) -> None:
        self.write(self.LIST, "site settings.yaml\nbase.yaml\n")
        self.write("site settings.yaml", "{}\n")
        for version in ("5.1.7", "5.1.7-qa"):
            with self.subTest(version=version):
                warnings, helm_args, out = self.deploy(
                    "ghcr",
                    chart_registry="oci://charts.invalid/team",
                    chart_version=version,
                    release="my-release",
                    namespace="my-ns",
                    values="a.yaml  b.yaml",
                    helm_flags=["--dry-run", "--set", "note=a b"],
                )
                self.assertEqual(warnings, 0)
                self.assertEqual(
                    helm_args,
                    [
                        "upgrade",
                        "--install",
                        "my-release",
                        "oci://charts.invalid/team/helx",
                        "--version",
                        version,
                        "--namespace",
                        "my-ns",
                        "--values",
                        "site settings.yaml",
                        "--values",
                        "base.yaml",
                        "--values",
                        "a.yaml",
                        "--values",
                        "b.yaml",
                        "--dry-run",
                        "--set",
                        "note=a b",
                    ],
                )
                self.assertEqual(
                    out,
                    "Deploying oci://charts.invalid/team/helx\n"
                    f"  version   {version}\n"
                    "  release   my-release\n"
                    "  context   fixture-context\n"
                    "  namespace my-ns\n"
                    "  values    site settings.yaml\n"
                    "            base.yaml\n"
                    "            a.yaml\n"
                    "            b.yaml\n",
                )

    def test_an_exact_version_needs_no_git(self) -> None:
        with patch.object(ci, "git_run", side_effect=AssertionError("git was called")):
            _, helm_args, _ = self.deploy(
                "ghcr", chart_registry="oci://r", chart_version="5.1.7"
            )
        self.assertEqual(helm_args[3:6], ["oci://r/helx", "--version", "5.1.7"])

    def test_warnings_are_printed_and_counted_before_the_summary(self) -> None:
        self.write(self.LIST, "gone.yaml\n")
        warnings, helm_args, out = self.deploy(
            "ghcr", chart_registry="oci://r", chart_version="1.0.0"
        )
        self.assertEqual(warnings, 1)
        self.assertNotIn("--values", helm_args)
        self.assertTrue(
            out.startswith(f"WARNING: {self.LIST} line 1 names gone.yaml"), out
        )
        self.assertTrue(out.endswith("  values    (none)\n"), out)

    def test_namespace_is_chosen_or_the_deploy_stops(self) -> None:
        self.assertEqual(local.deploy_namespace("t", "mine", "theirs", "c"), "mine")
        self.assertEqual(local.deploy_namespace("t", "", "theirs", "c"), "theirs")
        for context, shown in (("fixture-context", "fixture-context"), ("", "<none>")):
            with self.subTest(context=context):
                with self.assertRaises(local.LocalError) as raised:
                    local.deploy_namespace("helm-deploy-from-local", "", "", context)
                self.assertEqual(
                    str(raised.exception),
                    "No namespace to deploy into: NAMESPACE is unset and context\n"
                    f"{shown} selects none. Deploying into 'default' is not assumed.\n"
                    "Name one for this command:\n"
                    "  make helm-deploy-from-local NAMESPACE=<ns>\n"
                    "or set one on the context, for every command that follows:\n"
                    "  kubectl config set-context --current --namespace=<ns>",
                )

    def test_a_missing_namespace_stops_after_the_warnings(self) -> None:
        self.write(self.LIST, "gone.yaml\n")
        out = io.StringIO()
        with self.assertRaises(local.LocalError):
            local.deploy_plan(
                self.root,
                "ghcr",
                target="t",
                release="helx",
                local_values_file=self.LIST,
                chart_registry="oci://r",
                chart_version="1.0.0",
                out=out,
            )
        self.assertTrue(out.getvalue().startswith("WARNING:"))
        self.assertNotIn("Deploying", out.getvalue())

    def test_cli_passes_helm_flags_after_the_double_dash(self) -> None:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), captured_stderr():
            status = local.main(
                [
                    "deploy-plan",
                    "ghcr",
                    "--target=t",
                    "--release=helx",
                    "--chart-registry=oci://r",
                    "--chart-version=1.0.0",
                    "--namespace=ns",
                    f"--local-values-file={self.LIST}",
                    "--values=",
                    "--",
                    "--dry-run",
                    "--",
                    "--set",
                    "x=it's $HOME",
                ],
                root=self.root,
            )
        self.assertEqual(status, 0)
        self.assertEqual(bash_array(stdout.getvalue(), "warnings"), ["0"])
        self.assertEqual(
            bash_array(stdout.getvalue(), "helm_args"),
            [
                "upgrade",
                "--install",
                "helx",
                "oci://r/helx",
                "--version",
                "1.0.0",
                "--namespace",
                "ns",
                "--values",
                "base.yaml",
                "--dry-run",
                "--",
                "--set",
                "x=it's $HOME",
            ],
        )

    def test_only_deploy_plan_accepts_arguments_after_the_double_dash(self) -> None:
        with captured_stderr(), self.assertRaises(SystemExit):
            local.main(["image-plan", "--target=t", "--", "--dry-run"], root=self.root)
        with captured_stderr(), self.assertRaises(SystemExit):
            local.main(
                [
                    "deploy-plan",
                    "local",
                    "--target=t",
                    "--release=r",
                    "--local-values-file=f",
                ]
            )


class GhcrVersionTests(GitFixtureTest):
    # The checkout says 9.0.0. origin's develop is at 5.1.8, but the cached
    # origin/develop still says 5.1.7.

    def build_fixture(self) -> None:
        self.write_chart(UMBRELLA, name="helx", version="9.0.0")
        checkout = self.commit("checkout")
        self.add_origin()
        self.write_chart(UMBRELLA, name="helx", version="5.1.7")
        cached = self.commit("develop 5.1.7")
        self.git("push", "-q", "origin", "HEAD:develop")
        self.write_chart(UMBRELLA, name="helx", version="5.1.8")
        self.commit("develop 5.1.8")
        self.git("push", "-q", "origin", "HEAD:develop")
        self.git("update-ref", "refs/remotes/origin/develop", cached)
        self.git("reset", "-q", "--hard", checkout)

    def deploy(self) -> tuple[int, list[str], str]:
        self.write("values.yaml", "{}\n")
        self.write("list", "values.yaml\n")
        out = io.StringIO()
        warnings, helm_args = local.deploy_plan(
            self.root,
            "ghcr",
            target="helm-deploy-from-ghcr",
            release="helx",
            local_values_file="list",
            chart_registry="oci://ghcr.io/helxplatform/helm-charts",
            namespace="ns",
            out=out,
        )
        return warnings, helm_args, out.getvalue()

    def test_the_candidate_comes_from_origin_develop_after_a_fetch(self) -> None:
        warnings, helm_args, out = self.deploy()
        self.assertEqual(warnings, 0)
        self.assertEqual(
            helm_args[3:6],
            [
                "oci://ghcr.io/helxplatform/helm-charts/helx",
                "--version",
                "5.1.8-develop",
            ],
        )
        self.assertIn(
            "  version   5.1.8-develop (current develop candidate, from origin/develop)\n",
            out,
        )

    def test_a_failed_fetch_stops_instead_of_using_the_cached_ref(self) -> None:
        self.break_origin()
        with self.assertRaises(local.LocalError) as raised:
            self.deploy()
        self.assertEqual(
            str(raised.exception),
            "Cannot fetch origin develop, so the current\n"
            "develop candidate is unknown. Name a version instead:\n"
            "  make helm-deploy-from-ghcr CHART_VERSION=<version>",
        )

    def test_a_develop_without_a_chart_stops_instead_of_using_the_checkout(
        self,
    ) -> None:
        self.git("fetch", "-q", "origin", "develop")
        self.git("reset", "-q", "--hard", "origin/develop")
        self.git("rm", "-q", f"{UMBRELLA}/Chart.yaml")
        self.commit("develop without a chart")
        self.git("push", "-q", "origin", "HEAD:develop")
        with self.assertRaises(local.LocalError) as raised:
            self.deploy()
        self.assertEqual(
            str(raised.exception),
            f"Cannot read {UMBRELLA}/Chart.yaml from origin/develop, so the\n"
            "current develop candidate is unknown. Name a version instead:\n"
            "  make helm-deploy-from-ghcr CHART_VERSION=<version>",
        )


class ShellAssignmentTests(unittest.TestCase):
    def test_bash_reads_back_every_value_unchanged(self) -> None:
        values = [
            "",
            "plain",
            "two words",
            "it's",
            '"quoted"',
            "$HOME",
            "*",
            "a\nb",
            "-x",
            "back\\slash",
        ]
        script = local.shell_assignments({"count": 3, "items": values, "empty": []})
        self.assertEqual(bash_array(script, "items"), values)
        self.assertEqual(bash_array(script, "count"), ["3"])


class SplitTests(unittest.TestCase):
    def test_ci_never_imports_local(self) -> None:
        text = (REPO / ".github/scripts/ci.py").read_text(encoding="utf-8")
        imported = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("local", imported)
        # Catches loading it by path instead of by an import statement.
        self.assertNotIn("local.py", text)

    def test_local_only_code_left_ci(self) -> None:
        for name in (
            "image_plan",
            "unreleased_images",
            "unreleased_images_warning",
            "_app_version_released",
        ):
            with self.subTest(name=name):
                self.assertFalse(hasattr(ci, name))
        for command in ("image-plan", "unreleased-images"):
            with (
                self.subTest(command=command),
                captured_stderr(),
                self.assertRaises(SystemExit),
            ):
                ci.parse_args([command])


if __name__ == "__main__":
    unittest.main()
