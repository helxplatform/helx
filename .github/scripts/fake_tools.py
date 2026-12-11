"""Functions that fake tool calls like docker, helm, and the chart builder so the Make
targets can run without a cluster, a registry, a Docker daemon, or the network.

How it is wired up: the test puts a small script per tool in its bin/ folder, the only
folder on PATH. bin/docker, bin/helm, bin/kubectl, bin/kind and bin/builder are
two-line shell scripts that run this file with the tool's name first, for example
python fake_tools.py docker build ... (one function per tool below, found
through the TOOLS table). bin/ci.py is a two-line Python file instead,
because Make runs ci.py as $(PYTHON) $(CI_SCRIPT), and it does the same with
the name ci.py.

Every fake appends one JSON line to the file named by FAKE_TOOLS_LOG, with tool
(the name), args (the argument list) and, for the builder only, CHART_PACKAGE_DIR
(the output folder Make hands the builder through the environment; null when unset).
The test reads that log back after each make run. Switches a test can set in the
environment of a make run: FAKE_DOCKER_EXIT (exit code of every docker command, default
0; 1 makes docker build fail and makes docker image inspect report a missing image),
FAKE_BUILDER_EXIT (exit code of the chart builder, default 0) and
FAKE_KUBECTL_NAMESPACE (what kubectl reports as the current context's namespace,
default context-ns; empty means the context has none). helm and kind always succeed.
kubectl only knows the two questions the Makefile asks: config current-context
(answers fixture-context) and config view --minify --output jsonpath={..namespace}.
Any other kubectl call, and every ci.py call (the targets under test must not run
ci.py at all), counts as unexpected: it prints 'TOOL: unexpected call: ARGS' to
stderr, exits 1, and is marked as unexpected in the log, and the test fails any make
run with an unexpected call even when the Makefile ignored the failure. To fake a new
tool, add a function, add it to TOOLS, and add its name to FAKE_COMMANDS in
integration_make_chart.py. Uses only the standard library."""

import json
import os
import sys


class UnexpectedCall(Exception):
    pass


def helm(args):
    """Fakes running helm. Returns 0."""
    return 0


def kind(args):
    """Fakes running kind. Returns 0."""
    return 0


def docker(args):
    """Fakes running docker. Returns an exit code of `$FAKE_DOCKER_EXIT`, which
    is set by the test runner to simulate a failed docker run."""
    return int(os.environ.get("FAKE_DOCKER_EXIT", "0"))


def builder(args):
    """Fakes running the chart builder. Returns an exit code of
    `$FAKE_BUILDER_EXIT`, which is set by the test runner to simulate a failed
    builder run."""
    return int(os.environ.get("FAKE_BUILDER_EXIT", "0"))


def kubectl(args):
    """Fakes running kubectl. Returns 0 or raises an UnexpectedCall if the args
    are not recognized."""
    if args == ["config", "current-context"]:
        print("fixture-context")
        return 0
    if args == ["config", "view", "--minify", "--output", "jsonpath={..namespace}"]:
        print(os.environ.get("FAKE_KUBECTL_NAMESPACE", "context-ns"), end="")
        return 0
    raise UnexpectedCall


def ci_py(args):
    """Fake for ci.py. Always raises UnexpectedCall because the Make targets
    under test should not run it.

    The Make targets under test must not run .github/scripts/ci.py at all any
    more (that logic moved to .github/scripts/local.py), and the test points
    Make's CI_SCRIPT at bin/ci.py, which hands the call to this function. Some
    recipes ignore a failed command, for example build-helx-chart only prints
    a warning when its unreleased-images check fails, so without this fake a
    stray ci.py call could fail quietly and no test would notice. Without its
    TOOLS entry the call crashes with a `KeyError` before anything is logged,
    which defeats the check, so keep both."""
    raise UnexpectedCall


TOOLS = {
    "helm": helm,
    "kind": kind,
    "docker": docker,
    "builder": builder,
    "kubectl": kubectl,
    "ci.py": ci_py,
}


def main():
    tool, args = sys.argv[1], sys.argv[2:]
    call = {"tool": tool, "args": args}
    if tool == "builder":
        # Make tells the builder where to put the package through the
        # environment, not through an argument, so record that too.
        call["CHART_PACKAGE_DIR"] = os.environ.get("CHART_PACKAGE_DIR")
    try:
        exit_code = TOOLS[tool](args)
    except UnexpectedCall:
        call["unexpected"] = True
        print(f"{tool}: unexpected call: {args}", file=sys.stderr)
        exit_code = 1
    with open(os.environ["FAKE_TOOLS_LOG"], "a", encoding="utf-8") as log:
        log.write(json.dumps(call) + "\n")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
