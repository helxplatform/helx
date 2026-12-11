# HeLx CI/CD

The repository uses three GitHub Actions workflows:

- [`workflows/ci.yml`](workflows/ci.yml) validates pull requests and manual
  image builds without registry credentials. Nothing it produces leaves the
  runner.
- [`workflows/develop.yml`](workflows/develop.yml) validates pushes to
  `develop`, then publishes the mutable `develop` candidate channel.
- [`workflows/publish.yml`](workflows/publish.yml) serializes publication from
  `main`, reconciles immutable artifacts, and optionally creates a release.

The workflows deliberately show the publication order in YAML. Custom code is
limited to metadata validation, matrix generation, release-manifest generation,
and Helm dependency assembly that cannot be expressed safely in workflow YAML.

## Workflow order

```mermaid
flowchart TD
    Test[Validate CI configuration and versions] --> Common[Lint or publish helx-common]
    Common --> Services[Validate or publish every service chart]
    Services --> Umbrella[Validate or publish the umbrella chart]
    Common --> Images[Validate changed images]
    Services --> CandidateImages[develop only: publish develop-sha images]
    CandidateImages --> Candidate[develop only: publish the version-develop umbrella]
    Umbrella --> ProductionImages[Publish or reuse semantic image tags]
    ProductionImages --> Decision{Umbrella version increased?}
    Decision -->|No| Done[Publication complete]
    Decision -->|Yes| Release[Create manifest, tag, and GitHub Release]
```

`helx-common` is always processed first. If it cannot be built, linted, or
published, no service chart, umbrella chart, image, or release proceeds. This is
intentional, for two reasons:

- Every service chart depends on this library chart, and the umbrella depends on
  the service charts, so none of them can build while it is broken. During a
  build the library is packaged from this tree, not pulled from the registry,
  because each service chart pins exactly the in-tree version (`appstore` pins
  `helx-common` `0.2.1`, which is what `deploy/helm/helx-common/chart` contains).
- Those service charts still name `oci://ghcr.io/helxplatform/helm-charts` as
  where `helx-common` comes from. On `main` the library is published there
  first, so the version a service chart names already exists in the registry by
  the time that service chart is published.

## Scripts

The `scripts/` directory contains three kinds of scripts:

- code the workflows run
- code only the Makefile runs
- the tests for both

If the scripts need a new package, add it to `.github/requirements-ci.txt`. The
venv should be updated automatically when `requirements-ci.txt` changes the next
time the scripts are run thanks to using a stamp file as a dependency of each of
the targets (`PYTHON_READY` evaluates the `PYTHON` being used and decides if
`VENV_STAMP` is old, and if it is, it rebuilds the venv).

### ci.py

The `ci.py` script is the main entrypoint for the CI workflow. It is run by the
workflow and by the Makefile. Also, editing `ci.py` on a pull request rebuilds
every image because `REBUILD_ALL_IMAGE_PATHS` lists it. That's intentional.

Requirements:
- Python 3.12 plus the requirements listed in `.github/requirements-ci.txt`
- Locally, Make builds `.venv` before running `ci.py`

### helm-build-chart.sh

The `helm-build-chart.sh` script builds one chart, the same way in both CI and
locally. It gathers the chart's dependencies (taking charts from the checkout
when they exist), lints with the CI lint values (see
`.github/helm/lint-values/`), checks to make sure `allowPrivilegeEscalation` is
not enabled, and packages the chart.

Usage:

```sh
helm-build-chart.sh CHART_DIR [--local-images TAG "SERVICES"|all [REGISTRY] | \
  --develop-images TAG]
```

In CI it is run by the `publish-charts` action, which every chart job in all
three workflows uses. It adds --develop-images only for develop's candidate.
Locally, make build-chart, make build-common-chart, and make build-helx-chart
run it. It's shared between CI and local builds so they can't drift apart.

In CI, it writes `chart-name`, `chart-version`, and `package` to
`$GITHUB_OUTPUT`. Otherwise it prints the package path. If `CHART_PACKAGE_DIR`
is set, it puts the package there.

### helm-preflight.sh

The `helm-preflight.sh` script is run by the `publish-charts` action (CI-only),
just before publishing a released (non--develop) chart. It stops a released
chart version from being overwritten in the registry. This script queries the
registry, so it isn't for local use.

Usage:

```sh
helm-preflight.sh OCI_REGISTRY CHART_DIR [LOCAL_PACKAGE]
```

Outcomes:

| What it finds | Result |
| --- | --- |
| That name and version isn't in the registry | `publish-needed=true` |
| It exists, and its contents match exactly | `publish-needed=false`, so rerunning a publish is harmless. It unpacks the dependency archives inside the package too, so a difference in gzip timestamps alone doesn't count. |
| It exists with different contents | fails, blocks publishing |
| No local package was given, but the version exists | fails, blocks publishing |
| Any unclear answer from the registry | fails, blocks publishing |

### local.py

The `local.py` script is a helper for local development only. No CI workflow
runs it. `local.py` builds a "plan" of what the Makefile should run and passes
it back to the Makefile, which then executes it. `local.py` only prints data
for Make to stdout. All messages go to stderr.

`local.py` imports `ci.py` so `ci.py` should be careful to never import
`local.py` in return. The test `test_ci_never_imports_local` verifies this,
just in case.

The README's DevEx section is the user-facing guide to the targets `local.py`
supports.

## CI validation

`CI` runs on every pull request and on manual dispatch. Its stable
branch-protection result is `CI gate`. It passes only when every job succeeded;
a skipped or cancelled job fails it, and it reports even when the run is
cancelled, because branch protection would read a skipped gate as passing.

Editing a pull request's title, description, or base branch reruns all of CI
on the same commit (`edited` cannot be narrowed to base-branch changes before
a run starts), and the newer run cancels the one in progress. The cancelled
run's gate fails, and the newer run's gate replaces it once that run finishes,
so the pull request shows red in between, never green. A run cancelled by hand
stays red until it is re-run.

Pushes to `develop` are handled by
`Develop channel`, which repeats the same validation before publishing anything,
so the two do not build the same images twice.

It performs these checks:

1. install the pinned CI dependency from [`requirements-ci.txt`](requirements-ci.txt);
2. run the post-push tests (`make ci-tests-all`, which includes the pre-push tests);
3. validate every chart, lock, image definition, and ignore file, and check that
   each configured Dockerfile exists (details in
   [What validate-config checks](#what-validate-config-checks));
4. require service chart `version` increases when a changed file would land in the
   chart's package;
5. require `appVersion` increases when a changed file would reach an image's
   build context;
6. run `actionlint` against the workflows;
7. lint and package `deploy/helm/helx-common/chart`;
8. lint and package every discovered `services/*/chart`;
9. lint `deploy/helm/helx-chart`, render it to check that no container allows
   privilege escalation (see
   [Privilege escalation](#privilege-escalation)), and package it; and
10. build only affected images without logging in or pushing.

All charts are validated instead of maintaining a changed-chart dependency
planner. The repository currently has few enough charts that the simpler,
predictable behavior is preferable to optimizing individual lint jobs.

Version checks run on pull requests into `main` and into `develop`, and again on
direct pushes to `develop` and `main`. The `develop` candidate channel
vendors service charts straight out of the tree, so a chart edited without a
version bump could otherwise ship under a version already published with
different content. A pull request into any other branch skips them: its changes
are judged when that branch's own pull request into `develop` or `main` runs.
Manual validation runs have no base revision to compare against and are exempt.

"Bump" means the same thing everywhere: a changed chart version or image
`appVersion` must sit **above what is already released**, and may not regress
against the base. What has been released is read from `--release-ref`, and that
depends on where the change is going:

- **Into `main`** (pull requests, and pushes once they land): the base itself.
  Charts and `v<appVersion>` images are published immutably only from `main`, so
  its base is what is released, and every changed version must increase over it.
  A hotfix straight into `main` must raise every version it touches. After a
  push, `origin/main` is the commit being checked, so reading the release from
  it would compare every version with itself and always pass.
- **Into `develop`** (pull requests, and direct pushes): `origin/main`. Rather
  than having to increase on every change, a version need only sit above what
  `main` has released.

"Released" means:

- for the umbrella, the highest `v*` tag that is in the release ref's history and
  whose `deploy/helm/helx-chart/Chart.yaml` has that `version:`. Other `v*` tags
  are ignored, such as a subtree upstream's own (helx-ui's `v6.4.4` is a helx-ui
  commit with no umbrella chart) or one pushed from a branch that never reached
  `main`;
- for a service chart, the `version` in the release ref's copy of its `Chart.yaml`;
- for an image, the owning chart's `appVersion` on the release ref.

A chart that does not exist on `main` has never been released, so it has no
floor. A version *equal* to the released one passes only when the packaged files
are identical to that release (the chart's own `.helmignore` decides what is
packaged; for an image, its `sources`, `excludes`, and `.dockerignore`). That is
what merging a hotfix from `main` back into `develop` produces: the same content
under the same version is not a second artifact. For the umbrella, "that release"
is the tree at the `v*` tag. If the release ref is missing the check fails
rather than silently dropping the floor. No registry is queried. The umbrella's dependency pins are still enforced.

Without this, two pull requests into `develop` that each edit appstore would
force 6.0.5 and then 6.0.6, and 6.0.5 would never ship. With it:

```text
main has appstore 6.0.4, develop has 6.0.4  -> next pull request editing appstore must raise it
pull request picks 6.0.5                    -> merges, develop has 6.0.5
next pull request editing appstore, 6.0.5   -> merges, 6.0.5 is still above main's 6.0.4
pull request sets appstore to 6.0.4         -> rejected: not above main's 6.0.4
merge leaves appstore at 6.0.5 over 6.0.6   -> rejected: below the base, a bad conflict resolution
pull request into main at 6.0.5             -> publishes 6.0.5
hotfix on main publishes 6.0.6              -> develop is still at 6.0.5
main merged back, appstore identical, 6.0.6 -> merges: same files as the published 6.0.6
main merged back, develop edits too, 6.0.6  -> rejected: different content, must pick 6.0.7
```

Because every service chart a pull request edits must sit above its released
version, a candidate normally does not vendor a chart under a version that is
already published with different content. A hotfix opens one gap. Say `develop`
has given its own appstore edits 6.0.5 while `main` is still at 6.0.4, and a
hotfix on `main` then publishes a different 6.0.5. Until `main` is merged back,
nothing re-checks appstore unless a pull request edits it, so candidates vendor
`develop`'s 6.0.5 while the registry holds `main`'s. The merge back closes it:
appstore then differs from the published 6.0.5 and must move to 6.0.6, as in the
last row above. Closing it sooner would mean checking every chart against `main`
on each `develop` push.

The umbrella follows the same rule against the `v*` tags. The practical effect is
one version decision per release cycle instead of one per pull request, made by the
person who knows whether their change is a patch, a minor, or a major:

```text
released 4.6.2                  -> develop still at 4.6.2, next pull request must raise it
pull request picks 4.6.3        -> merges, candidates publish to 4.6.3-develop
next pull request, no change    -> merges, still 4.6.3-develop
pull request picks 4.7.0        -> merges, candidates publish to 4.7.0-develop
next pull request, no change    -> merges, still 4.7.0-develop
pull request into main at 4.7.0 -> releases 4.7.0
```

Nothing implements those channels. The candidate tag is derived from the umbrella
version, so raising it to 4.7.0 simply starts publishing `4.7.0-develop`. Older
versions such as `4.6.3-develop` stop receiving updates. `make candidate-version`
predicts the name from your checkout, not from GHCR.

Because develop always sits above the last release, `<version>-develop` is an
honest preview of `<version>` and correctly sorts below it. Before the first `v*`
release there is nothing to sit above, so the umbrella is unconstrained.

On `main` the base is the release, so the required increase over the base
reappears there, where publication would otherwise fail the immutability
preflight. Never let a check on `main` read the release from `origin/main`.

### What counts as a change

A version bump is only demanded when a changed file can actually affect the
artifact, and each artifact's own ignore file is the authority on that:

- **Charts** consult the chart's `.helmignore`. Editing `.gitignore` cannot
  change a package, so it never gates; editing `Chart.yaml`, `Chart.lock`,
  `values.yaml`, `templates/`, or the `.helmignore` itself does.
- **Images** consult `excludes` in [`ci/images.yaml`](ci/images.yaml) and the
  build context's `.dockerignore`. A path Docker never receives cannot change
  the image.

Both matchers follow Go's `filepath.Match`, which Helm and Docker use: `*` and
`?` never cross a path separator. The rules those ignore files themselves must
follow (baseline `.helmignore` patterns, no excluding the chart essentials, no
`!` or `**` in a `.dockerignore`) belong to `validate-config`, and are covered
in [What validate-config checks](#what-validate-config-checks).

The practical consequence is that the fix for a spurious version bump is usually
to correct the ignore file, not to add a CI exception. If a README never reaches
an image, add it to that service's `.dockerignore`.

Manual dispatch accepts one image target or `all`. The target is validated against
the normalized image inventory generated from [`ci/images.yaml`](ci/images.yaml);
there are no per-service workflows or shell `case` mappings.

## What validate-config checks

`make ci-validate-everything` just runs `python .github/scripts/ci.py
validate-config`. It is a static check written in plain Python: it reads files
and compares them against a set of rules. It never runs `helm` or `docker`, so
nothing gets linted, rendered, packaged, or built here. This section walks
through what it actually checks, for each file type.

### Charts (`Chart.yaml`)

For every chart under `services/*/chart`, plus the common and umbrella charts:

- `Chart.yaml` must parse, and its `version` and `appVersion` must be strict
  `x.y.z` SemVer.
- Every dependency must be pinned to an exact version. The dependency list in
  `Chart.yaml` has to match `Chart.lock` exactly (name, version, and
  repository). This is also how ranges like `^1.0.0` get rejected: a range can
  never equal a lock entry.
- `file://` dependencies must resolve to a real chart in the tree, and that
  chart's name and version must match the pin.
- Two charts cannot share a name.
- A dependency that also exists in this tree must be pinned to exactly the
  in-tree version, so bumping a service chart without bumping the umbrella pin
  fails. Library charts are exempt from this rule. A library is shared by
  several charts, and if the rule applied, every chart using it would have to
  bump its pin in the same commit as any library edit. Instead, each chart
  stays on the library version it was written for and moves up when it chooses
  to.

`validate-config` does not run `helm lint`, render templates, or package
anything. This check is plain Python with one dependency, so it runs fast
and anywhere; in the CI self-test job, in `make pre-push`, on any machine
with the project venv. We just want `validate-config` to be a first line of
defense, not a full chart build replacement.

### Locks (`Chart.lock`)

- A chart that declares dependencies must have a `Chart.lock`, and a chart
  with no dependencies must not carry a stale one.
- The lock must match what `make sync-lock` would regenerate, byte for byte,
  including the digest. The digest is computed the same way Helm computes it,
  with no registry access needed.
- When a lock is stale, the error tells you the exact fix: regenerate with
  `python .github/scripts/ci.py sync-lock <chart-dir>`.

### `.helmignore`

- Every chart must have a `.helmignore`.
- It must contain all the baseline patterns listed in `REQUIRED_HELMIGNORE`
  in [`scripts/ci.py`](scripts/ci.py).
- It must not exclude `Chart.yaml`, `values.yaml`, or `templates/`, because
  every chart has to package those.

### Image definitions (`ci/images.yaml`)

- `registry` must be `containers.renci.org/helxplatform` (Harbor).
- Every image needs all required fields, a unique name, and a `chart`,
  `context`, `dockerfile`, `sources`, and `excludes` that all point at paths
  that really exist.
- The image's `component` has to match the owning chart's name, and that
  chart's `appVersion` must be strict `x.y.z`.
- `tag_path` and `repository_path` must be keys the chart's `values.yaml`
  actually declares. A pin that lands nowhere would be invisible, so this
  catches it up front.

### `.dockerignore`

This one is a syntax check only. `!` negation and `**` are rejected because
the image version gate cannot reason about them. The fix for an unsupported
pattern is to rewrite the entry, not to add a CI exception.

### Dockerfiles

The check here is just that the configured Dockerfile exists. It is never
parsed or linted, and nothing is built. A syntax error in a Dockerfile only
shows up when something actually builds the image: the build jobs in CI, or
`make build` locally.

## Helm charts

### Layout

CI discovers:

```text
deploy/helm/helx-common/chart   shared library, always first
deploy/helm/helx-chart          umbrella, always last
services/*/chart                service charts
```

Adding a service chart under that layout automatically adds it to validation and
publication.

All three workflows handle charts through
[`actions/publish-charts`](actions/publish-charts/action.yml). Each use of it
builds, lints, and packages one chart with
[`scripts/helm-build-chart.sh`](scripts/helm-build-chart.sh), and publishes it
when asked.

### Dependency rules

- A chart with dependencies must commit `Chart.lock`.
- `Chart.yaml` and `Chart.lock` must contain identical dependency
  name/version/repository tuples.
- A dependency whose name matches a chart in this repository must be pinned to
  exactly that chart's version. This is the rule that keeps the tree and the
  umbrella honest: without it, bumping a service chart and forgetting the
  umbrella pin silently drops the change from the umbrella while CI stays green.
  Bump the service chart and the umbrella pin in the same change.
- Every dependency is pinned to an exact version, so `Chart.lock` needs no
  resolution and is derivable from `Chart.yaml` with no registry access.
  Regenerate it with `make sync-locks` (every chart) or `make sync-helx-lock`
  (umbrella only) rather than `helm dependency update`; `make check-locks`
  verifies without writing. If a `Chart.lock` has an unresolved Git conflict,
  either sync target recreates it from the merged `Chart.yaml` and stages that
  resolution. Because no resolution is involved, this also works for a dependency
  version that is not published yet, which `helm dependency
  update` cannot do. The digest reproduces Helm's `resolver.HashReq`.
- Repository-owned dependencies should use
  `oci://ghcr.io/helxplatform/helm-charts` in committed metadata.
- Generated `charts/` directories and dependency archives are not committed.
- CI assembles the exact lock locally: if a repository chart with the locked
  name and version is present, CI packages that source; otherwise it pulls the
  locked external or OCI artifact.

The exact-version local substitution is what allows a pull request to validate a
new `helx-common` or service version before it exists in GHCR. It does not change
committed dependency metadata and never substitutes a different local version.
The two image-pinned builds (the `develop` candidate and a local umbrella built
with `SERVICES`) match local charts by name alone; see [Develop candidate channel](#develop-candidate-channel).
If no exact local chart exists, validation authenticates to GHCR with the job
`GITHUB_TOKEN` and pulls the version recorded in `Chart.lock`. `publish: false`
prevents a push; it does not disable dependency resolution.

### Lint values

`helm lint` and the render checks give each chart the values in
[`helm/lint-values/<chart name>.yaml`](helm/lint-values), when that file
exists. They exist only where a chart's defaults cannot render offline,
typically because a chart-managed Secret requires values: those files switch it
to `existingSecret` mode, which needs no credentials. Left out, helx-common's
missing-value check prints `[INFO] Fail: ...` on every lint, since `helm lint`
logs a template `fail` instead of stopping.

The umbrella has no file of its own to keep in step. `ci.py lint-values` builds
its values from its dependencies' files, each nested under that subchart's key,
so `appstore.yaml` lands under `appstore:`. A `helx.yaml` would be applied on
top, for values that belong to the umbrella itself; none exists today. Every
file has to be named after a chart in this repository, which `validate-config`
checks, since a misspelt one would otherwise stop applying silently.

### Privilege escalation

AKS runs an Azure Policy in deny mode that rejects any pod with a container that
does not set `securityContext.allowPrivilegeEscalation: false`. The policy judges
pods, not Deployments, so a violating chart still installs; its pods just never
appear, and the only trace is a `FailedCreate` event on the ReplicaSet.

Every chart therefore defaults its container security context to that setting,
and building the umbrella renders it with `helm template` and fails on any
container, init container included, that leaves it unset or true. It renders the
umbrella once with its own defaults and once for every environment under
`deploy/helm/values/azure/envs`, because an environment's values can override
what a chart defaults to. Other platforms do not enforce the policy and are not
rendered; `PRIVILEGE_ESCALATION_PLATFORMS` in `scripts/ci.py` lists the ones
that are.

Each chart kept the values key that already reached its containers, so the name
differs. ambassador, ldap-sync, ui, and user-mutator call it `securityContext`;
appstore, appstore-prepuller, appstore-sockets, pod-reaper, and resty call it
`containerSecurityContext`; helx-ldap sets it in the values it passes to its
openldap subchart. appstore-sockets also has a `securityContext` value that no
template reads, so setting it has no effect.

The renders layer the umbrella's lint values (see
[Lint values](#lint-values)), then the platform defaults and environment
values, then [`helm/render-values/helx.yaml`](helm/render-values/helx.yaml),
which turns on optional containers so they are checked too. The lint values
point every chart-managed Secret at an existing one, so the renders need no
credentials even though `helm template` cannot look Secrets up. Run it on
its own with `python .github/scripts/ci.py check-privilege-escalation
deploy/helm/helx-chart` once the umbrella's dependencies are vendored, which
`make build-helx-chart` does.

Tycho's app pods are not rendered by any chart. Its pod template,
`services/appstore/appstore/tycho/template/pod.yaml`, sets the field on every
container itself, and the user-mutator webhook also adds it to the Deployments
it mutates.

### Publication

Every `main` publication reconciles all charts rather than selecting changed
charts from Git history:

1. publish or reuse `helx-common`;
2. publish or reuse every service chart, with bounded parallelism; and
3. publish or reuse the umbrella chart.

Chart versions are immutable. [`scripts/helm-preflight.sh`](scripts/helm-preflight.sh)
normalizes local and existing packages, including nested dependency archives.
An identical version is reused; different content under an existing version
fails and requires a `Chart.yaml` version increase.

Charts publish to:

```text
oci://ghcr.io/helxplatform/helm-charts
```

Validation grants the job-scoped `GITHUB_TOKEN` `packages: read` for locked OCI
dependencies. Publication chart jobs elevate that permission to
`packages: write`. Personal package access is not inherited by `GITHUB_TOKEN`:
it represents the workflow repository, not the person who triggered the run.

## Develop candidate

Every push to `develop` republishes one deployable candidate of the umbrella:

```text
oci://ghcr.io/helxplatform/helm-charts/helx:<umbrella-version>-develop
```

The tag is a SemVer prerelease, so it always sorts below the matching release and
cannot be mistaken for one. It is deliberately **mutable**: each push overwrites
it, and the immutability preflight is skipped for candidates only.

The `plan-images` job derives one `develop-<SHA7>` tag from the event SHA and
emits it both in the image matrix and as the `image-tag` job output. Once the
image jobs succeed, `publish-candidate` passes that literal tag to the chart
action. The packager doesn't need a Git commit or a branch name. Three things
differ from a release build in [`scripts/helm-build-chart.sh`](scripts/helm-build-chart.sh):

1. local charts are matched by **name alone**, ignoring the locked version, so
   the archive describes the branch tree rather than what is already published;
2. the package is versioned via `helm package --version`, leaving `Chart.yaml`
   untouched; and
3. candidate image tags are merged into the umbrella's `values.yaml` before
   packaging and restored afterwards, because `helm package` accepts no value
   overrides.

Candidate mode applies only to the umbrella chart and refuses any other chart
directory. Images publish before the chart that pins them, so a cancelled run
leaves the channel behind rather than pointing at an image that was never built.

Images for a candidate are immutable and pinned to the exact commit:

```text
containers.renci.org/helxplatform/<repository>:develop-<short-sha>
```

Every configured image is planned on every `develop` push; existing tags are
reused on a rerun. The umbrella pins the managed images of its locked dependencies,
not every third-party image a Pod might use. A mutable chart version
paired with immutable image references is what keeps `IfNotPresent` from serving
a stale layer.

To deploy the published candidate, use `make helm-deploy-from-ghcr`. To test
unpublished chart edits against the same images, use `make build-helx-chart
SERVICES=all TAG=develop-<short-sha>` with the tag from a successful run. This
packages your checkout as `<version>-local` without publishing it. `SERVICES=all`
pins the same images the candidate pins: every image the umbrella depends on.
Both paths can use identical images; only the develop workflow publishes
`<version>-develop`.

The workflow's stable branch-protection result is `Develop channel gate`.

## Container images

[`ci/images.yaml`](ci/images.yaml) is the only image-build inventory. It lists
image-bearing services and exceptional variants; the planner expands each entry
using the documented service defaults into source paths, chart ownership,
contexts, Dockerfiles, and Harbor repositories for:

The mapping intentionally contains only services that produce container images;
chart-only services remain covered by generic Helm chart discovery.

- appstore;
- appstore-prepuller;
- appstore-sockets server and monitoring;
- ldap-sync;
- UI; and
- user-mutator.

Pull requests build affected images with the GitHub Actions cache and no Harbor
credentials. Chart-only changes are excluded from image-source detection. A
change to [`actions/build-service`](actions/build-service),
[`ci/images.yaml`](ci/images.yaml), [`scripts/ci.py`](scripts/ci.py), or
[`workflows/ci.yml`](workflows/ci.yml) builds every image instead, because those
files decide how all images are selected and built
(`REBUILD_ALL_IMAGE_PATHS` in `ci.py`). When
no image sources changed, the matrix runs one clearly labeled no-op job so the
workflow remains successful without showing an unresolved matrix expression.

Each image records the values key that carries its tag, defaulting to
`image.tag`. Set `tag_path` in `ci/images.yaml` when a chart reads something else
— `appstore-prepuller` uses `controller.image.tag` and the `appstore-sockets`
monitoring variant uses `monitoring.image.tag`. `validate-config` requires the
configured path to be declared in the chart's `values.yaml`, because a path the
chart does not read would make candidate image pins silently ineffective.

On `main`, publication reconciles every configured semantic image reference:

```text
containers.renci.org/helxplatform/<repository>:v<chart-appVersion>
```

[`actions/build-service/action.yml`](actions/build-service/action.yml) first
inspects the semantic reference. An existing immutable tag is reused; a missing
tag is built and pushed directly with provenance and SBOM attestations. There
are no staging tags, promotion jobs, or digest artifacts passed between jobs.
Harbor must enforce immutability for semantic `v*` tags.

Every image-bearing service is currently a locked umbrella dependency, so all of
them appear in compatibility releases. A service that is validated and published
without being locked as a dependency is excluded from the release manifest.

## Releases

The version in `deploy/helm/helx-chart/Chart.yaml` is the authoritative HeLx
release version. A normal `main` push creates a release only when that value
increases. Documentation, CI-only, and independent component changes do not
consume release versions.

The release tag is `v<umbrella-version>`. It is annotated with a concise message
and must either be absent or already point to the same commit. The full
compatibility data is attached to the GitHub Release as
`helx-release-manifest.json`; it is not duplicated inside the Git tag.

The manifest is derived from:

- the umbrella chart name and version;
- the exact dependency tuples and digest in the umbrella `Chart.lock`;
- metadata read from the exact packaged dependency archives; and
- registry digests resolved from semantic image tags for locked dependencies.

It therefore records the umbrella's deployable dependency set, not every latest
chart in the checkout.

Manual `Publish` dispatch can set `release-current` to repair or create the
release for the current umbrella version. It cannot supply an arbitrary version.
If the tag exists at another commit, publication fails rather than moving it.

Moving the umbrella chart into its current path does not itself create a
release. Make the next release explicit by increasing its chart version.

## Repository configuration

Define these repository-level GitHub Actions secrets for Harbor:

```text
CONTAINERHUB_USERNAME
CONTAINERHUB_PASSWORD
```

GitHub Actions must be allowed to grant:

- `packages: write` to chart publication jobs; and
- `contents: write` to the optional release job.

Protect `main` and `develop` with pull requests, current-branch requirements,
restricted force pushes/deletions, and the `CI gate` required check. `Develop
channel gate` is the equivalent result for pushes that land on `develop`. Protect `.github/**` with a certain user list once the CI maintainers are
known. Publication uses one `publish-main` concurrency group and does not cancel a
running publication. GitHub Actions may replace an older pending run with a
newer one; this is safe because every run reconciles the complete immutable
chart and image inventory.

## Adding a chart or image

For a chart:

1. place service chart code under `services/<name>/chart`;
2. commit a `.helmignore` carrying the baseline patterns; the version gate reads
   it to decide what counts as a change;
3. use strict `x.y.z` chart versions;
4. commit `Chart.lock` whenever dependencies are declared; and
5. add a values override under `helm/lint-values/<chart-name>.yaml` only when
   default values cannot be linted safely; the umbrella picks it up too (see
   [Lint values](#lint-values)); and
6. default every container's `securityContext` to
   `allowPrivilegeEscalation: false`, or the umbrella build fails (see
   [Privilege escalation](#privilege-escalation)).

For an image:

1. follow the conventional service layout described in
   [`ci/images.yaml`](ci/images.yaml) whenever possible;
2. add the service to the `services` mapping in `ci/images.yaml`, using only
   overrides for non-standard paths, repositories, or image variants;
3. ensure the chart defines strict `x.y.z` `appVersion` metadata;
4. exclude chart-only files from the Docker build context; and
5. set `tag_path` if the chart reads a tag key other than `image.tag`; and
6. make the image a locked umbrella dependency if it belongs in compatibility
   releases.

A service with an `images` mapping creates multiple image targets from one
chart. This is the intended way to represent services such as
`appstore-sockets`; it does not need a separate workflow. No new workflow is
required.

## Local checks

| Suite | Command | When it is required |
|---|---|---|
| Pre-push tests | `make ci-tests` | Before pushing, as part of `make pre-push`. |
| Post-push tests | `make ci-tests-all` | In the self-test job of all three CI workflows. CI reruns the pre-push tests, then runs the additional checks. |

If you want to run most of what CI does, run:

```bash
make ci-tests-all
make ci-validate-everything
make ci-check-versions BASE=origin/develop
make build-common-chart
make build-helx-chart
git diff --check
```

These wrap `.github/scripts/ci.py` and run it through the project virtualenv, so
they work without activating anything. Invoking `python3 .github/scripts/ci.py`
directly uses your system interpreter, which usually has no PyYAML; use
`.venv/bin/python` or activate the venv if you prefer calling it by hand. See the
DevEx section of the [root README](../README.md) for the full developer workflow.

`check-versions` compares committed revisions by default, which is what CI does
and what publication acts on. Pass `--include-untracked` for local runs: it
compares the working tree and adds untracked files, so a check that passes
locally does not then fail in CI once you commit. Creating a chart file such as
`.helmignore` is the usual way to hit that, because it is packaged into the chart
and therefore requires a version bump.

Workflow YAML is linted by `actionlint` in CI, not locally: `self-test` downloads
the pinned 1.7.12 release, verifies its checksum, and runs it over
`.github/workflows/*.yml`. There is deliberately no local target for it, because
workflow files change rarely and CI already gates them on every pull request and
every push to `develop`.

If you are editing workflows and want the faster loop, install it yourself and
match the pinned version so a local pass means the same thing as a CI pass:

```bash
brew install actionlint     # then check the version matches 1.7.12
actionlint .github/workflows/*.yml
```
