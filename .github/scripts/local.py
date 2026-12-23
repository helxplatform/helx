#!/usr/bin/env python3
"""Python logic implementation for the make targets that facilitate deployment
from a local machine.

ci.py is what GitHub CI runs, local.py is what the Make targets on a developer's
machine run. This file also imports ci.py.

stdout carries only data for Make, either tab-separated image-plan rows or shell
assignments that Make evals (values are quoted with shlex.quote, so paths with
spaces survive); every message, warning, and error goes to stderr.
"""

from __future__ import annotations

import argparse
import os
import shlex
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, TextIO

# ci.py sits next to this file. The dependency runs one way only: ci.py serves
# GitHub CI and must never import this file.
import ci

ALL_SERVICES = "all"
# The Makefile reads image-plan rows positionally, in this order.
IMAGE_PLAN_COLUMNS = ("component", "name", "reference", "context", "dockerfile")
RELEASE_REMOTE = "origin"
RELEASE_BRANCH = "main"
DEVELOP_REMOTE = "origin"
DEVELOP_BRANCH = "develop"
UMBRELLA_CHART_NAME = "helx"
NO_CONTEXT = "<none>"


class LocalError(Exception):
    """Error carrying the exact text a Make target used to echo before
    stopping, possibly several lines. main() prints it to stderr unchanged, with
    no ::error:: prefix, and exits 1. Errors raised by ci.py helpers stay
    ci.CIError and keep their ::error:: prefix."""


def check_services(words: Sequence[str]) -> None:
    """Rejects SERVICES that mixes all with service names, for example
    SERVICES="all ui", with a helpful message. Takes SERVICES already split on
    whitespace. Every command that reads SERVICES runs it, including chart-plan,
    where SERVICES is optional."""
    # 'all' is the whole list, so mixing it with service names means one of the
    # two was not meant.
    if ALL_SERVICES in words and len(words) != 1:
        raise LocalError(
            "SERVICES=all already covers every service; remove the other names."
        )


def image_components(root: Path, config_path: Path | None = None) -> list[str]:
    """Returns every component named in `config_path` (defaults to
    `.github/ci/images.yaml`), sorted, each once even when it builds several images
    (user-mutator builds two). This is what SERVICES=all stands for. Raises ci.CIError
    when images.yaml cannot be read, so a broken inventory stops the target instead of
    quietly selecting nothing."""
    return sorted(ci.component_images(root, config_path))


def expand_services(
    root: Path, services: str, config_path: Path | None = None
) -> list[str]:
    """Turns the SERVICES string into a list of component names

    Names are returned in the order given and are not checked against images.yaml here.
    An empty or blank SERVICES gives an empty list."""
    words = services.split()
    check_services(words)
    if words == [ALL_SERVICES]:
        return image_components(root, config_path)
    return words


def require_services(
    root: Path, target: str, services: str, config_path: Path | None = None
) -> list[str]:
    """The SERVICES check for build-helx-images, load-helx-images, and
    push-helx-images"""
    words = services.split()
    check_services(words)
    if not words:
        raise LocalError(
            "\n".join(
                [
                    f'SERVICES is required, for example: make {target} SERVICES="user-mutator ui"',
                    "Use SERVICES=all for every service listed below.",
                    "Services that produce images:",
                    *(
                        f"  {component}"
                        for component in image_components(root, config_path)
                    ),
                ]
            )
        )
    return expand_services(root, services, config_path)


def image_plan(
    root: Path,
    services: Iterable[str] | None = None,
    config_path: Path | None = None,
    registry: str | None = None,
) -> list[dict[str, Any]]:
    """Return the build inputs for each image, optionally limited to some services."""
    grouped = ci.component_images(root, config_path, registry)
    selected = ci.selected_components(grouped, services)
    plan: list[dict[str, Any]] = []
    for component in sorted(grouped):
        if selected is not None and component not in selected:
            continue
        plan.extend(grouped[component])
    return plan


def image_plan_rows(plan: Iterable[dict[str, Any]]) -> list[str]:
    """Formats an image plan as the tab-separated rows the image-plan
    command prints

    One row per image, columns in a certain order: component, name, reference
    (registry plus repository, for example containers.renci.org/helxplatform/helx-ui),
    build context, dockerfile."""
    return [
        "\t".join(str(image[column]) for column in IMAGE_PLAN_COLUMNS) for image in plan
    ]


def chart_plan(
    root: Path,
    chart_dir: str,
    services_str: str,
    tag: str | None,
    registry: str,
    config_path: Path | None = None,
) -> tuple[list[str], str | None]:
    """Works out how make build-helx-chart calls the chart builder,
    .github/scripts/helm-build-chart.sh. Returns the builder's arguments and the
    message to print first, or None.

    Service names are not checked against images.yaml here; the builder does that."""
    services = services_str.split()
    check_services(services)
    if services:
        if not tag:
            raise LocalError(
                "TAG is empty: omit TAG for the local default, or specify the tag you built."
            )
        pin_all = services == [ALL_SERVICES]
        # The builder receives 'all' itself; this only proves it means something.
        if pin_all and not image_components(root, config_path):
            raise LocalError("No image components resolved for SERVICES=all.")
        selection = ALL_SERVICES if pin_all else " ".join(services)
        pinned = "every image the umbrella depends on" if pin_all else selection
        # Make's $(if) ignored a blank IMAGE_REGISTRY here, unlike the test below.
        pin_registry = registry if registry.strip() else ""
        where = f" at {pin_registry}" if pin_registry else ""
        message = f"Pinning {pinned} to {tag}{where}; every other image keeps its chart defaults"
        arguments = [chart_dir, "--local-images", tag, selection]
        if pin_registry:
            arguments.append(pin_registry)
        return arguments, message
    if registry:
        raise LocalError(
            "IMAGE_REGISTRY only reaches the chart through an image pin, and\n"
            'nothing is pinned here. Add SERVICES="a b" for the services you\n'
            "pushed, or SERVICES=all if that was all of them."
        )
    return [chart_dir], None


def _app_version_released(local: str, released: str | None) -> bool:
    """Return whether main has already published the image for local.

    main only ever raises an appVersion, so one below main's was released
    earlier on the way up.
    """
    if released is None:
        return False
    if local == released:
        return True
    try:
        return ci.SemVer.parse(local) < ci.SemVer.parse(released)
    except ci.CIError:
        return False


def unreleased_images(
    root: Path,
    pinned: Iterable[str] | None = None,
    release_ref: str = ci.DEFAULT_RELEASE_REF,
    config_path: Path | None = None,
) -> list[tuple[dict[str, Any], str, str | None]]:
    """List the umbrella's images that will pull a v<appVersion> nobody built.

    An image left unpinned falls back to v<appVersion>, and those are only
    built when main is pushed. Between merging an image change into develop
    and releasing it, a local build of develop therefore points that chart at
    an image that does not exist yet, and nothing says so until the cluster
    reports ErrImagePull.

    `pinned` names the components build-helx-chart pins to TAG; their tag
    wins, so they are skipped. It also decides which local charts the build
    packages: with nothing pinned it takes a local chart only when its version
    equals the lock, and otherwise pulls the published chart, whose image was
    released with it; with something pinned it is a local build, which takes
    every local chart by name.

    A tag already set in the umbrella's or the chart's own values.yaml is not
    v<appVersion>, so it is not judged. Values files passed at install time are
    not visible here.

    Returns (image, local appVersion, released appVersion or None) per image.
    """
    grouped = ci.component_images(root, config_path)
    pinned_components = ci.selected_components(grouped, pinned) or set()
    umbrella = root / ci.UMBRELLA_DIR
    locked = {
        dependency.name: dependency.version
        for dependency in ci.exact_locked_dependencies(umbrella)
    }
    umbrella_values = ci.read_yaml(umbrella / "values.yaml")
    released = ci.ReleasedCharts(root, release_ref)
    found: list[tuple[dict[str, Any], str, str | None]] = []
    for component in sorted(grouped):
        if component not in locked or component in pinned_components:
            continue
        for image in grouped[component]:
            chart_dir = root / image["chart"]
            label = ci.relative_path(root, ci.chart_file(chart_dir))
            chart = ci.read_yaml(ci.chart_file(chart_dir))
            if (
                not pinned_components
                and ci.metadata_value(chart, "version", label) != locked[component]
            ):
                continue
            tag_path = image.get("tag_path", ci.DEFAULT_TAG_PATH)
            if ci.values_at(umbrella_values.get(component), tag_path) or ci.values_at(
                ci.read_yaml(chart_dir / "values.yaml"), tag_path
            ):
                continue
            app_version = ci.optional_metadata_value(chart, "appVersion", label)
            if app_version is None:
                continue
            released_version = released.field(chart_dir, "appVersion")
            if not _app_version_released(app_version, released_version):
                found.append((image, app_version, released_version))
    return found


def unreleased_images_warning(
    found: Sequence[tuple[dict[str, Any], str, str | None]], release_ref: str
) -> str:
    """Explain unreleased images and how to deploy without them."""
    lines = [
        "::warning::These images have not been released, so pods using them will ",
        "fail with ErrImagePull:",
    ]
    for image, app_version, released_version in found:
        where = (
            f"{release_ref} has appVersion {released_version}"
            if released_version is not None
            else f"not on {release_ref} yet"
        )
        lines.append(f"  {image['reference']}:v{app_version}  ({where})")
    overrides = " ".join(
        f"--set {image['component']}.{image.get('tag_path', ci.DEFAULT_TAG_PATH)}"
        "=develop-<short-sha>"
        for image, _, _ in found
    )
    lines += [
        "v* images are only built when main is pushed. Point them at an image that",
        "exists, such as the develop-<short-sha> CI built for a develop commit:",
        "  - add their services to SERVICES and build and push them under your TAG,",
        "  - pin every service to develop: SERVICES=all TAG=develop-<short-sha>, or",
        "  - override them when deploying:",
        f'      HELM_FLAGS="{overrides}"',
    ]
    return "\n".join(lines)


def fetch(root: Path, remote: str, branch: str) -> bool:
    """Runs `git fetch --quiet REMOTE BRANCH` in root and returns whether it
    worked.

    Its output is captured, so nothing reaches stdout, which Make reads. Callers
    decide what a failure means: one might stop the deploy, while another might
    warn and carry on with the ref it already has."""
    return (
        ci.git_run(root, "fetch", "--quiet", remote, branch, check=False).returncode
        == 0
    )


def _expand_home(entry: str) -> str:
    # Only a bare ~ or a leading ~/ is expanded, as the shell version did; ~user
    # and $VARIABLES are left as written.
    if entry == "~" or entry.startswith("~/"):
        return os.path.expanduser("~") + entry[1:]
    return entry


def values_files(root: Path, list_path: str) -> tuple[list[str], list[str]]:
    """Reads LOCAL_VALUES_FILE, the untracked list of values files both helm-deploy
    targets pass to Helm. Returns (files that exist, warnings).

    Rules:
        - One path per line
        - Leading and trailing spaces and tabs are trimmed
        - Blank lines and lines starting with # are skipped
        - A relative path is relative to the repository root
        - A bare ~ or a leading ~/ becomes the home directory, and nothing else is
          expanded
    """
    listed = root / list_path
    if not listed.is_file():
        return [], [
            (
                f"WARNING: no local values file at {list_path}.\n"
                "         Create it there, with one values-file path per line,\n"
                "         each relative to the repository root, for example:\n"
                "           deploy/local-dev/my-cluster-values.yaml\n"
                "           deploy/local-dev/my-secret-values.yaml\n"
                "         It is gitignored, so it stays out of the repository."
            )
        ]
    files: list[str] = []
    warnings: list[str] = []
    entries = 0
    lines = listed.read_text(encoding="utf-8").split("\n")
    for line_number, line in enumerate(lines, start=1):
        entry = line.strip(" \t")
        if not entry or entry.startswith("#"):
            continue
        entries += 1
        entry = _expand_home(entry)
        if not (root / entry).is_file():
            warnings.append(
                f"WARNING: {list_path} line {line_number} names {entry}, which does not exist.\n"
                "         That file's values will not reach this release."
            )
            continue
        files.append(entry)
    if entries == 0:
        warnings.append(
            f"WARNING: {list_path} names no values files.\n"
            "         Add one values-file path per line, each relative to the\n"
            "         repository root; blank lines and # comments are ignored."
        )
    return files, warnings


def local_package(root: Path, pointer: str) -> str:
    """Finds the archive helm-deploy-from-local installs

    build-helx-chart leaves a pointer file, by default dist/charts/.helx-chart.path,
    whose contents point to the archive it packaged. Returns that path as written in
    the file, minus trailing newlines. Fails when the pointer is missing or names an
    archive that no longer exists. Another archive sitting in CHART_DIST is never used
    instead.
    """
    pointer_file = root / pointer
    if not pointer_file.is_file():
        raise LocalError(
            f"No packaged umbrella chart at {pointer}.\nRun: make build-helx-chart"
        )
    package = pointer_file.read_text(encoding="utf-8").rstrip("\n")
    if not (root / package).is_file():
        raise LocalError(
            f"{pointer} names {package}, which no longer exists.\n"
            "Run: make build-helx-chart to package it again."
        )
    return package


def develop_candidate(root: Path, chart_dir: str, target: str) -> str:
    """Predicts the develop candidate version that helm-deploy-from-ghcr
    would install when CHART_VERSION is empty.

    Fetches origin develop first and fails if that fetch does not work, because
    a stale ref could name the wrong candidate. Then reads CHART_DIR/Chart.yaml
    from origin/develop with git show, never from this checkout and never from a
    registry, and returns its version plus -develop. Raises LocalError on
    failure to predict the develop candidate."""
    ref = f"{DEVELOP_REMOTE}/{DEVELOP_BRANCH}"
    if not fetch(root, DEVELOP_REMOTE, DEVELOP_BRANCH):
        raise LocalError(
            f"Cannot fetch {DEVELOP_REMOTE} {DEVELOP_BRANCH}, so the current\n"
            "develop candidate is unknown. Name a version instead:\n"
            f"  make {target} CHART_VERSION=<version>"
        )
    version = ci.historical_chart_version(root, ref, f"{chart_dir}/Chart.yaml")
    if version is None:
        raise LocalError(
            f"Cannot read {chart_dir}/Chart.yaml from {ref}, so the\n"
            "current develop candidate is unknown. Name a version instead:\n"
            f"  make {target} CHART_VERSION=<version>"
        )
    return ci.candidate_version(version)


def deploy_namespace(
    target: str, namespace: str, context_namespace: str, context: str
) -> str:
    """Picks the namespace to deploy into.

    Namespace is picked from NAMESPACE if set, otherwise from the current
    kubectl context. Make looks that up with kubectl and passes it in, along
    with the context name. With neither it fails rather than assuming a default,
    and the message names the context (or <none> with recommended fixes)."""
    chosen = namespace or context_namespace
    if not chosen:
        raise LocalError(
            "\n".join(
                [
                    "No namespace to deploy into: NAMESPACE is unset and context",
                    f"{context or NO_CONTEXT} selects none. Deploying into 'default' is not assumed.",
                    "Name one for this command:",
                    f"  make {target} NAMESPACE=<ns>",
                    "or set one on the context, for every command that follows:",
                    "  kubectl config set-context --current --namespace=<ns>",
                ]
            )
        )
    return chosen


def deploy_summary(
    release: str, context: str, namespace: str, values: Sequence[str]
) -> list[str]:
    """The lines every deploy prints under its 'Deploying ...' heading."""
    lines = [
        f"  release   {release}",
        f"  context   {context or NO_CONTEXT}",
        f"  namespace {namespace}",
    ]
    if not values:
        return lines + ["  values    (none)"]
    lines.append(f"  values    {values[0]}")
    lines.extend(f"            {entry}" for entry in values[1:])
    return lines


def deploy_plan(
    root: Path,
    source: str,
    *,
    target: str,
    release: str,
    local_values_file: str,
    namespace: str = "",
    context: str = "",
    context_namespace: str = "",
    values: str = "",
    helm_flags: Sequence[str] = (),
    pointer: str | None = None,
    chart_registry: str | None = None,
    chart_version: str = "",
    chart_dir: str = str(ci.UMBRELLA_DIR),
    out: TextIO | None = None,
) -> tuple[int, list[str]]:
    """Works out the Helm arguments for a local or GHCR deploy.

    Returns (number of warnings, the Helm arguments after the word `helm`).
    Make asks before deploying when the warning count is above zero (which is
    always for ghcr), then runs helm with the arguments."""
    out = sys.stderr if out is None else out
    warnings = 0

    def warn(message: str) -> None:
        nonlocal warnings
        print(message, file=out)
        warnings += 1

    if source == "local":
        if pointer is None:
            raise ValueError("a local deploy needs the package pointer")
        package = local_package(root, pointer)
        chart_args = [package]
        heading = [f"Deploying {package}"]
    elif source != "ghcr":
        raise ValueError(f"unknown deploy source: {source!r}")
    files, list_warnings = values_files(root, local_values_file)
    for message in list_warnings:
        warn(message)
    if source == "ghcr":
        if chart_registry is None:
            raise ValueError("a GHCR deploy needs the chart registry")
        chart = f"{chart_registry}/{UMBRELLA_CHART_NAME}"
        version, version_source = chart_version, ""
        if not version:
            ref = f"{DEVELOP_REMOTE}/{DEVELOP_BRANCH}"
            version = develop_candidate(root, chart_dir, target)
            version_source = f" (current develop candidate, from {ref})"
        chart_args = [chart, "--version", version]
        heading = [f"Deploying {chart}", f"  version   {version}{version_source}"]
    chosen = deploy_namespace(target, namespace, context_namespace, context)
    shown = files + values.split()
    for line in heading + deploy_summary(release, context, chosen, shown):
        print(line, file=out)
    helm_args = ["upgrade", "--install", release, *chart_args, "--namespace", chosen]
    for entry in shown:
        helm_args += ["--values", entry]
    helm_args.extend(helm_flags)
    return warnings, helm_args


def shell_assignments(variables: dict[str, Any]) -> str:
    """Renders variables as bash assignments, one per line, for a Make
    recipe to eval.

    A list or tuple becomes an array, name=('a' 'b c'), and anything else a
    scalar, name='value'. Every value goes through shlex.quote, so spaces,
    quotes, dollar signs, globs, and newlines arrive unchanged and nothing in
    them runs."""
    lines = []
    for name, value in variables.items():
        if isinstance(value, (list, tuple)):
            lines.append(
                f"{name}=({' '.join(shlex.quote(str(item)) for item in value)})"
            )
        else:
            lines.append(f"{name}={shlex.quote(str(value))}")
    return "".join(f"{line}\n" for line in lines)


def parse_args(
    argv: Sequence[str], passthrough: Sequence[str] = ()
) -> argparse.Namespace:
    """Parses the command line input that Make builds.

    Make passes every option as --name=value, so a value that starts with a dash
    still reads as a value. passthrough is what followed a bare -- (main splits
    it off first); only deploy-plan accepts it, as HELM_FLAGS.
    Options per subcommand:
    image-plan --target --services --registry;
    chart-plan --chart-dir --services --tag --registry;
    unreleased-images --pinned --release-ref;
    deploy-plan local --target --release --namespace --context
                      --context-namespace --local-values-file --values
                      --pointer;
    deploy-plan ghcr --chart-registry --chart-version --chart-dir;"""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    plan = commands.add_parser("image-plan")
    plan.add_argument("--target", required=True)
    plan.add_argument("--services", default="")
    plan.add_argument("--registry", default="")

    chart = commands.add_parser("chart-plan")
    chart.add_argument("--chart-dir", default=str(ci.UMBRELLA_DIR))
    chart.add_argument("--services", default="")
    chart.add_argument("--tag")
    chart.add_argument("--registry", default="")

    unreleased = commands.add_parser(
        "unreleased-images",
        help="warn about umbrella images a local build leaves on a v<appVersion> "
        "that main has not built yet; what it finds is a warning, not a failure",
    )
    unreleased.add_argument(
        "--pinned",
        default="",
        help="services build-helx-chart pins to TAG; empty for a build that pins nothing",
    )
    unreleased.add_argument("--release-ref", default=ci.DEFAULT_RELEASE_REF)

    deploy = commands.add_parser("deploy-plan")
    deploy.add_argument("source", choices=("local", "ghcr"))
    deploy.add_argument("--target", required=True)
    deploy.add_argument("--release", required=True)
    deploy.add_argument("--namespace", default="")
    deploy.add_argument("--context", default="")
    deploy.add_argument("--context-namespace", default="")
    deploy.add_argument("--local-values-file", required=True)
    deploy.add_argument("--values", default="")
    deploy.add_argument("--pointer")
    deploy.add_argument("--chart-registry")
    deploy.add_argument("--chart-version", default="")
    deploy.add_argument("--chart-dir", default=str(ci.UMBRELLA_DIR))

    args = parser.parse_args(list(argv))
    if passthrough and args.command != "deploy-plan":
        parser.error(f"{args.command} accepts nothing after --")
    if args.command == "deploy-plan":
        if args.source == "local" and args.pointer is None:
            parser.error("deploy-plan local requires --pointer")
        if args.source == "ghcr" and args.chart_registry is None:
            parser.error("deploy-plan ghcr requires --chart-registry")
    args.helm_flags = list(passthrough)
    return args


def main(argv: Sequence[str] | None = None, root: Path | None = None) -> int:
    """Entry point.

    Splits off everything after the first bare -- as HELM_FLAGS, runs one
    subcommand against root (the current directory unless a test passes
    another), and returns the exit code: 0, or 1 after printing a `LocalError`
    verbatim or a `ci.CIError` or `OSError` as `::error::MESSAGE`, all on
    stderr."""
    arguments = list(sys.argv[1:] if argv is None else argv)
    passthrough: list[str] = []
    if "--" in arguments:
        split = arguments.index("--")
        arguments, passthrough = arguments[:split], arguments[split + 1 :]
    args = parse_args(arguments, passthrough)
    root = Path.cwd() if root is None else root
    try:
        if args.command == "image-plan":
            services = require_services(root, args.target, args.services)
            registry = args.registry if args.registry.strip() else None
            for row in image_plan_rows(image_plan(root, services, registry=registry)):
                print(row)
        elif args.command == "chart-plan":
            builder_args, message = chart_plan(
                root, args.chart_dir, args.services, args.tag, args.registry
            )
            if message:
                print(message, file=sys.stderr)
            sys.stdout.write(shell_assignments({"builder_args": builder_args}))
        elif args.command == "unreleased-images":
            if not fetch(root, RELEASE_REMOTE, RELEASE_BRANCH):
                print(
                    f"warning: could not fetch {RELEASE_REMOTE} {RELEASE_BRANCH}; "
                    "what counts as released may be stale.",
                    file=sys.stderr,
                )
            pinned = expand_services(root, args.pinned)
            found = unreleased_images(
                root, pinned or None, release_ref=args.release_ref
            )
            if found:
                print(
                    unreleased_images_warning(found, args.release_ref), file=sys.stderr
                )
        elif args.command == "deploy-plan":
            warnings, helm_args = deploy_plan(
                root,
                args.source,
                target=args.target,
                release=args.release,
                local_values_file=args.local_values_file,
                namespace=args.namespace,
                context=args.context,
                context_namespace=args.context_namespace,
                values=args.values,
                helm_flags=args.helm_flags,
                pointer=args.pointer,
                chart_registry=args.chart_registry,
                chart_version=args.chart_version,
                chart_dir=args.chart_dir,
            )
            sys.stdout.write(
                shell_assignments({"warnings": warnings, "helm_args": helm_args})
            )
        return 0
    except LocalError as exc:
        print(exc, file=sys.stderr)
        return 1
    except (ci.CIError, OSError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
