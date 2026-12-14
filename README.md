## HeLxPlatform

This is the HeLxplatform monorepo. From July 2026 and onward all changes to the code should flow through here. In effort to make HeLx simple to maintain, deploy and automate the platform has been united into a Majestic Monorepo!

## DevEx

Everything CI does can be run locally with the same scripts CI uses, so you can
get a green answer before pushing. The CI internals are documented separately in
[`.github/CI.md`](.github/CI.md); this section is the working developer's
view.

If you're looking for an overview of the HeLx application and and want to understand how it works, start with the [AGENTSINIT.md](AGENTSINIT.md) file. This file is primarily for agents to quickly understand the codebase, but is also
a good starting point for anyone who wants to get plugged in.

### Prerequisites

You need `git`, `helm` 3.x, and Python 3.12 on your PATH. CI pins Helm 3.18.6.
Docker is only needed to build images.

See [Root Level Venv](#root-level-venv) for more information on Python tooling
and setup.

### First-time clone

```bash
make setup            # provision Python tooling, subtrees, remotes, and hooks
```

`make help` lists the setup targets and indexes the rest by topic, and
`make help-all-vars` lists every variable the targets accept.

Those topics are generated from the Makefile itself by
[deploy/local-dev/make-help.awk](deploy/local-dev/make-help.awk), so adding a
target means documenting it in one place.

### Root-level Venv

#### Python

Python tooling lives in a project virtualenv, which `make setup` ensures is
provisioned automatically, along with git remotes/service subtrees and git hooks.
Run `make setup` to set these up. Python tooling happens once and is re-run only
when `.github/requirements-ci.txt` changes (or if you previously had a different
Python version than 3.12 being used in the venv; `make setup` will rebuild it to
use 3.12 now).

Other Python targets also provision `.venv` automatically the first time, so you
can also skip the explicit step and just run what you need. Just know that you
must have Python 3.12 available for this to work. Here are the two main options
to install it:

- Homebrew (macOS): `brew install python@3.12`
- uv: `uv python install 3.12`

Do not `pip install` into your system Python — most modern installs are
externally managed (PEP 668) and will refuse. To use your own interpreter
instead, set `PYTHON`, which also disables the virtualenv entirely:

```bash
make PYTHON=/path/to/python ci-tests
```

You never need to activate the virtualenv. `make` targets and the scripts in
`.github/scripts/` invoke `.venv/bin/python` by path, which finds its own
packages whether or not it is activated. Activation is only a convenience if you
want to call `python` yourself.

NOTE: You may need to run `touch .venv/.ci-requirements` after switching to an
older branch that does not have the newest `develop` pulled into it,
temporarily. This is because the new Makefile pins Python 3.12 and marks a
finished venv with an empty stamp file, `.venv/.ci-requirements-3.12`, yet
branches and tags from before the 3.12 pin use an older Makefile that looks
for `.venv/.ci-requirements` instead. When it is missing they rebuild the venv
on top of the existing one with potentially a different python3 version, without
clearing it first. If python3 is not 3.12 and the venv was built on uv's Python
(`uv python install 3.12`), the result cannot start: every make target fails
with "No module named 'encodings'". A venv built on Homebrew's Python survives
it. To prevent this, the Makefile now also creates `.venv/.ci-requirements`
whenever it builds the venv, so an older checkout finds its marker and uses
the 3.12 venv as it is. Gotchas: a venv built before this change has no such
file, so run touch `.venv/.ci-requirements` once (or delete .venv and run
`make setup`). It does not help when the older branch has a different 
`.github/requirements-ci.txt`, because checking it out gives that file a new
timestamp and the old Makefile rebuilds anyway; the file is the same on every
branch today. Fix for a venv that already broke: rm -rf .venv, then on the
older branch run `make BOOTSTRAP_PYTHON=/path/to/a/real/python3.12 ci-pip-install`,
giving the interpreter's real path (for uv, under
`~/.local/share/uv/python/cpython-3.12-*/bin/python3.12`), not the
`~/.local/bin/python3.12` link, which the older Makefile cannot use. The extra
marker can go once nobody works on branches from before the pin to 3.12.

### Commands you will use often

| Command | What it does |
| --- | --- |
| `make pre-push` | Run the tests and checks required before pushing |
| `make ci-validate-everything` | Validate every chart, lock, `.helmignore`, image definition, and Dockerfile |
| `make ci-check-versions` | Run the version gate the way CI will |
| `make ci-tests` | Run the pre-push tests only |
| `make ci-tests-all` | Run the post-push suite as CI does: the pre-push tests plus the additional tests |
| `make sync-locks` | Regenerate every `Chart.lock` from its `Chart.yaml`; resolves and stages lock-only merge conflicts |
| `make check-locks` | Verify every lock without writing |
| `make build-chart SERVICE=<name>` | Vendor dependencies, lint, and package one service chart |
| `make build-helx-chart` | Package the umbrella chart |
| `make docker-build SERVICE=<name>` | Build one service image as CI builds it |
| `make candidate-version` | Predict the `-develop` chart version from this checkout (no fetch or registry lookup) |
| `make helm-deploy-from-ghcr` | Deploy the current `develop` candidate from GHCR |
| `make helm-deploy-from-local` | Deploy the umbrella chart `make build-helx-chart` packaged |
| `make uninstall-release RELEASE=<name>` | Uninstall a release and delete the storage and credentials Helm leaves behind |
| `make help` | List the setup targets and index the rest by topic |

### Before you push

```bash
make pre-push
```

That runs the pre-push tests, `validate-config`, the version gate, the lock check,
and a whitespace check. `make setup` also points `core.hooksPath` at
[`.githooks/`](.githooks), so `git push` runs the same checks. No package
manager, nothing downloaded. Bypass a single push with
`git push --no-verify`, and uninstall with `git config --unset core.hooksPath`.

The umbrella chart's version only has to sit **above the last release**, not
increase on every change. So the first pull request after a release picks the
next version — patch, minor, or major, whichever fits — and later pull requests
leave it alone. Once that increase lands on `develop`, CI publishes the next
successful candidate under the new `<version>-develop` name. Umbrella
dependency pins still have to move with the charts they point at.

The version gate compares against `develop` by default and includes uncommitted
and untracked files. That last part matters: without it a chart file you have
created but not yet committed is invisible, and a local pass can still fail in
CI. Override with `BASE=<ref>`, or `CHECK_VERSIONS_FLAGS=` for committed-only.
It also fetches `origin main` first, because the release floor is read from
`origin/main` and the `v*` tags; if the fetch fails it warns and uses what you
have.

### Values Files

`make helm-deploy-from-ghcr` and `make helm-deploy-from-local` both take values
files from two places, applied in this order:

1. every path listed in `deploy/local-dev/local-values-files.env`
2. every path in `VALUES="a.yaml b.yaml"`, so those win on any shared key

That first file is a useful place to enumerate local values files. Local
deploys usually need several values files, including ones holding secrets,
and retyping `--values` for each of them every time is how they get
forgotten. It is one path per line, each relative to the repository root,
with `~/` expanded for you; blank lines and `#` comments are ignored. It
is gitignored, so your cluster's paths and secrets stay out of the
repository. Start from the sample:

```bash
cp deploy/local-dev/local-values-files.env.sample deploy/local-dev/local-values-files.env
```

Then list your own files in it. For example:

```text
# deploy/local-dev/local-values-files.env
deploy/helm/values/azure/defaults/values.yaml
deploy/helm/values/azure/envs/ai-sb-test/values.yaml
~/helm-values/ai-sandbox/ai-sb-test-modern/secrets.yaml
...
```

A missing list, an empty one, or a line naming a file that is not there is a
warning rather than an error — but since the usual result is a release quietly
missing its secrets, the deploy asks before continuing.

### Deploying from GHCR

Every push to `develop` publishes a mutable "candidate" of the umbrella, pinned
to that commit's images, at
`oci://ghcr.io/helxplatform/helm-charts/helx:<umbrella-version>-develop`. It is
a SemVer prerelease, so it always sorts below the matching release. To deploy
the current one:

```bash
make chart-registry-login
make helm-deploy-from-ghcr RELEASE=<release-name> NAMESPACE=<deploy-namespace>
```

`make chart-registry-login` runs `helm registry login` for the host part of
`CHART_REGISTRY`, which is `ghcr.io` for the default
`oci://ghcr.io/helxplatform/helm-charts`. Helm logs in to a registry host, not
to a path inside it, and that one login covers every pull from the host. For
GHCR the username is your GitHub username and the password a personal access
token (classic) with the `read:packages` scope. Helm keeps the login, so you
only repeat this when the token changes or expires.

By default, the version deployed is the current candidate version, which comes
from concatenating the umbrella's version in `Chart.yaml` on `origin/develop`
with `-develop`. On an up-to-date `develop` checkout, this prints the candidate
version without deploying anything:

```bash
make candidate-version
```

`CHART_VERSION=<version>` deploys any other published umbrella version
instead, such as a release. Because a candidate is republished under the same
version until the umbrella version changes, you get the last successful publish
at that version. Right after a bump, the version inferred from `origin/develop`
might not have been published yet.

Before deploying it prints the chart, version, release, context, namespace, and
values files, reminds you to be logged in to GHCR, and asks for a `y`
confirmation every time, warnings or not. `ASSUME_YES=1` answers it in advance
for a non-interactive run; with no terminal to ask on, the deploy cancels
rather than assuming yes. To pass in your values files, see
[Values Files](#values-files).
`HELM_FLAGS` works as it does for a local build; see [Installing a local
build](#installing-a-local-build).

For deploying uncommitted work, see the next section.

### Deploying HeLx with your own build of one or more services

A Helm chart with dependencies cannot be rendered or installed from a directory
until the dependency archives are physically present in its `charts/`
subdirectory. Helm does not fetch them at install time. `make sync-locks` writes
only `Chart.lock`, which is metadata. `make build-helx-chart` is what actually
vendors every dependency and produces a self-contained `.tgz` you can install
anywhere.

**For work that is not pushed yet**, or if you just want to build everything locally:

1. Make your changes, then bump the service chart `version:` and its pin in
   `deploy/helm/helx-chart/Chart.yaml`. `make ci-validate-everything` will tell
   you if you miss either one.
2. Set environment variables for make targets. Only `SERVICES` is required,
   but set `TAG` as well: left unset, it is recomputed from HEAD on every
   command, so a commit between building the images and packaging the chart
   leaves the chart pointing at a tag nothing was built under.
   `IMAGE_REGISTRY` is optional and defaults to Harbor.

   ```bash
   export SERVICES="user-mutator ui"  # to build just these services; otherwise use "all"
   export TAG=test-my-branch  # default test-<short-sha>
   # export IMAGE_REGISTRY=myregistry.azurecr.io/helxplatform  # only for a registry other than Harbor
   ```

3. Build images for just the services you changed:

   ```bash
   make build-helx-images
   ```

   A service with several image variants, like `appstore-sockets`, builds all of them. 
   If you changed enough that listing them is a chore, `SERVICES=all` stands for every
   service that builds an image; it works on every step below, and cannot be combined
   with individual names.

   Images build for `linux/amd64`, the one architecture CI publishes, no matter
   what your workstation is. On Apple Silicon that means an emulated build, so
   it is slower than a native one. Override `IMAGE_PLATFORM` when the cluster
   you are aiming at is not amd64 -- a local `kind`/`minikube`/`k3d` on Apple
   Silicon wants `IMAGE_PLATFORM=linux/arm64`. Getting this wrong is not subtle:
   the pod starts and the container exits with `exec format error`.
4. Get those images to your cluster. For a local cluster, load them directly,
   no registry involved:

   ```bash
   make load-helx-images
   ```

   `kind`, `minikube`, and `k3d` are auto-detected; override with
   `CLUSTER_TOOL=` and `CLUSTER_NAME=`. For Sterling/Azure/ASHE, push to Harbor
   instead (`docker login containers.renci.org`):

   ```bash
   make push-helx-images
   ```

   To use a registry other than Harbor (your own ACR, for example) set
   `IMAGE_REGISTRY` to its base URL + project path, after logging in to it.
   By convention, the project path usually used is `helxplatform`, to match
   the Harbor project name.

   ```bash
   az acr login -n myregistry
   export IMAGE_REGISTRY=myregistry.azurecr.io/helxplatform
   make build-helx-images push-helx-images
   ```

   The value is a host, an optional port, and an optional project path;
   `localhost:5000` and `myregistry.azurecr.io/helxplatform` are both fine, and
   an `https://` prefix is dropped for you. Repository names are unchanged
   underneath it, so `ui` publishes as `myregistry.azurecr.io/helxplatform/helx-ui`.

   Because the project path is easy to forget and a missing one yields
   references nothing was ever pushed to, a remote registry not ending in
   `helxplatform` prints a warning and continues. Ignore it if you meant it. A
   `localhost` registry never warns, since those serve from their root.
   Set it on the build too: the images get tagged with the registry/project path
   at build time, so pushing with a different registry finds nothing.
5. Package the umbrella with those services pinned to your tag:

   ```bash
   make build-helx-chart
   ```

   With `SERVICES` set, this packages the umbrella as `<version>-local`. Matching
   service charts come from your working tree by name. Only the selected services'
   images are pinned to `TAG`; other tags keep their chart defaults. Here
   `SERVICES=all` pins every image the umbrella depends on, so a service that
   builds an image the umbrella doesn't deploy is skipped. With `SERVICES`
   unset, the package keeps the plain umbrella version and uses a local chart
   only when it matches the locked name and version.

   To test chart edits without rebuilding any images, use the tag from a successful
   develop run, e.g. `make build-helx-chart SERVICES=all TAG=develop-b27f1fa`
   (leave `IMAGE_REGISTRY` unset for Harbor). This still produces a `-local` chart;
   it doesn't check out that commit or deploy CI's chart. Unset the retired
   `CHANNEL`, `CHART_CHANNEL` and `CHART_CHANNEL_COMMIT` variables in old scripts.

   "Released" means built from `main`, because `v*` images are only built
   when `main` is pushed. A service whose image change has merged into
   `develop` but not reached `main` has an `appVersion` with no image behind
   it yet, so its pods fail with `ErrImagePull`. After packaging,
   `build-helx-chart` compares every image it left unpinned with
   `origin/main` and prints a warning naming each such image, with ways to
   point it at one that exists, such as the `develop-<short-sha>` image CI
   built for a `develop` commit.

   `SERVICES` does not set `enabled: true` for the services you name or
   `enabled: false` for the rest. Omitting a service does not disable it.
   What gets deployed is decided only by the `<name>.enabled` values in
   [`deploy/helm/helx-chart/values.yaml`](deploy/helm/helx-chart/values.yaml)
   and whatever your own `--values` file says. To install just what you
   rebuilt, turn the others off yourself at install time:

   ```bash
   helm upgrade --install helx /path/to/helx-<version>-local.tgz \
     -n <deploy-namespace> --values my-values.yaml \
     --set appstore.enabled=false --set appstore-sockets.enabled=false
   ```

   If you pushed to your own registry, pass it here as well, or the chart will
   still send the cluster to Harbor for those images (unless you `export`ed
   these variables to your shell session):

   ```bash
   make build-helx-chart SERVICES="user-mutator ui" \
     IMAGE_REGISTRY=myregistry.azurecr.io/helxplatform
   ```

   That writes both the tag and the repository for those services. Everything
   outside `SERVICES` keeps pulling from Harbor, so the cluster needs
   credentials for both registries unless you mirrored the rest yourself.
6. You can install the `.tgz` it prints:

   ```bash
   helm upgrade --install helx /path/to/helx-<version>-local.tgz \
     -n <deploy-namespace> --values my-values.yaml
   ```

   Or let `make helm-deploy-from-local` find that archive and your values
   files for you; see [Deploying and tearing down a local
   build](#deploying-and-tearing-down-a-local-build).

### Deploying and tearing down a local build

`make helm-deploy-from-local` installs what `make build-helx-chart` just
packaged, and `make uninstall-release` removes an installed release along with
most of the storage and credentials Helm deliberately leaves behind. Both talk
to whatever cluster your current `kubectl` context points at, and both print the
context and namespace before they do anything. Everything below about
`RELEASE`, `NAMESPACE`, `ASSUME_YES`, and `HELM_FLAGS` applies to
`make helm-deploy-from-ghcr` too.

#### Installing a local build

```bash
make build-helx-chart SERVICES="user-mutator ui"
make helm-deploy-from-local RELEASE=helx NAMESPACE=<deploy-namespace>
```

You do not need to name the archive. `build-helx-chart` writes its path to
`dist/charts/.helx-chart.path`, and `helm-deploy-from-local` reads it from
there, so the two always agree on which build is being installed. If that
pointer is missing, or names an archive that has been deleted, the deploy
stops and tells you to package again.

`RELEASE` defaults to `helx`. `NAMESPACE` defaults to whatever your context
selects; if you don't have a selected namespace, the deploy stops rather than
assuming something.

To pass in your values files, see [Values Files](#values-files). The deploy
asks for a `y` confirmation only when that values-file check warns.
`ASSUME_YES=1` answers it in advance for a non-interactive run; with no
terminal to ask on, the deploy cancels rather than assuming yes.

`HELM_FLAGS` is passed through to `helm upgrade --install` last, which is how
you get a dry run:

```bash
make helm-deploy-from-local RELEASE=helx NAMESPACE=<deploy-namespace> \
  HELM_FLAGS="--dry-run --debug"
```

#### Tearing down

```bash
make uninstall-release RELEASE=helx NAMESPACE=<deploy-namespace>
```

`helm uninstall` on its own does not leave the namespace clean. The
chart-managed Secrets are annotated `helm.sh/resource-policy: keep`, so that
handing a Secret's ownership to `existingSecret` or External Secrets does not
delete the live credentials mid-migration. The `data-*` claims belong to
StatefulSet `volumeClaimTemplates`, which Helm never owned in the first place.
All of that survives the uninstall and is then adopted by the next install,
which is exactly wrong when you are trying to start clean.

So this target uninstalls the release and then deletes those leftovers:

| Variable | Default |
| --- | --- |
| `UNINSTALL_PVCS` | `appstore-postgresql-pvc`, `data-$(RELEASE)-postgresql-0`, `data-$(RELEASE)-ldap-sync-postgres-0`, `data-openldap-0` |
| `UNINSTALL_SECRETS` | `$(RELEASE)-appstore-secrets`, `$(RELEASE)-appstore-sockets`, `$(RELEASE)-ldap-sync-secrets`, `$(RELEASE)-postgresql`, `openldap-credentials`, `pgadmin-env` |

`appstore-postgresql-pvc` is the one entry Helm normally deletes with the
release; it is listed so that a copy left behind by an older install goes too.

The shared user storage claim `stdnfs` also carries `helm.sh/resource-policy:
keep` and survives the uninstall, but it is deliberately left off the default
list: it holds every user's home directory, and on a dynamically provisioned
volume deleting the claim deletes the files with it. Name it to delete it:

```bash
make uninstall-release RELEASE=helx \
  UNINSTALL_PVCS="appstore-postgresql-pvc stdnfs data-helx-postgresql-0 data-helx-ldap-sync-postgres-0 data-openldap-0"
```

or simply delete it manually after using `make uninstall-release`.

Only the names that actually exist are touched, and everything found is listed
for confirmation before anything is deleted:

```text
Uninstalling helx
  context   my-cluster
  namespace my-namespace
  release   installed
  pvcs      appstore-postgresql-pvc data-helx-postgresql-0
  secrets   helx-appstore-secrets pgadmin-env
Deleting those claims destroys the data in them; this cannot be undone.
Proceed? [y/N]
```

`ASSUME_YES=1` skips that prompt; with no terminal to ask on, the target
cancels rather than assuming yes.

Unlike every other target here, `RELEASE` has to be named explicitly — the
`helx` default is not assumed for a command that deletes data. `NAMESPACE`
does resolve exactly as it does for the deploy, though.

A release that is already gone is not an error: the uninstall is skipped and
only the leftovers are deleted, which is what lets this finish a teardown that
stopped halfway. If nothing is there at all, it says so and exits cleanly.

Set either variable to override the list, or to empty to leave that kind of
resource alone:

```bash
make uninstall-release RELEASE=helx UNINSTALL_PVCS=
```

Two things it deliberately does not do. It deletes nothing the charts did not
create, `PersistentVolume`s included: a `Retain` volume outlives its claim, and
removing it is yours to do. And it takes no `HELM_FLAGS` — there is no dry run,
because the confirmation listing already is one.

### Artifact Cache

If deploying to an environment like ASHE, where the GitHub for `helx-apps` is
not accessible, you can use the artifact cache to host `helx-apps` within your
namespace. Get started by cloning the artifact-cache repo, installing the chart,
and running `make archive`:

```bash
git clone https://github.com/helxplatform/artifact-cache
cd artifact-cache
helm install artifact-cache -n <namespace> ./chart
set -a && source .env.sample && export NAMESPACE=<namespace>
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Before running the next command, make sure the actual `helx-apps` repo at
`https://github.com/helxplatform/helx-apps.git` has a branch that contains the 
context data you want to deploy, with a brand and the apps all the way you
want them. Once that's the case, run this:

```bash
make archive
```

Then, add these lines to your environment's override values file:

```yaml
resty:
  artifactCache:    # <------ 
    enabled: true   # <------ 
```

and change your `appstore:tycho:externalAppRegistryRepo:` and
`appstore-prepuller:appRegistry:repo:` values to be equal to:

```yaml
appstore:
  tycho:
    externalAppRegistryRepo: <your-app-base-url>/artifact/assets/helx-apps
appstore-prepuller:
  appRegistry:
    repo: <your-app-base-url>/artifact/assets/helx-apps
```

Once those lines are added, you've deployed, and `make archive` has been run successfully,
you should see the artifact cache enabled in the `helx` namespace. You might need to bounce
the `appstore` pod for the changes to take effect. Note that any time you need to make changes
to your `helx-apps` branch, you will need to run `make archive` again and bounce the `appstore`
pod.

### Working on a chart

Edit the chart, then:

```bash
make build-chart SERVICE=<name>
```

That runs exactly what CI runs: it vendors each locked dependency (preferring an
in-tree chart over the registry), runs `helm lint`, and packages the chart. It
prints the resulting `.tgz`, which you can install directly:

```bash
helm upgrade --install <release-name> /path/to/<name>-<version>.tgz -n <namespace>
```

Three rules the version gate will hold you to, so it's cheaper to do them up
front:

1. **Bump `version:` in `Chart.yaml`** if you changed anything in the service at all.
   Editing `.gitignore` does not count; editing `templates/`, `values.yaml`,
   `Chart.yaml`, `Chart.lock`, or `.helmignore` does. The chart's own
   `.helmignore` is the authority.
2. **If the chart is an umbrella dependency, bump its pin too.** The declared
   version in `deploy/helm/helx-chart/Chart.yaml` must equal the in-tree version.
   Without this the umbrella silently keeps shipping the previous version.
3. **Run `make sync-locks`** if you touched any `dependencies:` block, and commit
   the lock alongside the chart.

### Adding or changing a dependency

Edit `dependencies:` in `Chart.yaml`, then:

```bash
make sync-locks
```

Do **not** use `helm dependency update`. Every dependency here is pinned to an
exact version, so the lock needs no resolution and `sync-locks` derives it with
no network and no registry login. That also means it works for a version that is
not published yet. A bumped service chart is not in GHCR until the merge to
`main`, which `helm dependency update` cannot handle.

Semantic ranges such as `^1.0.0` are rejected. A range can never equal a
resolved lock entry, so `validate-config` fails. Use exact versions!

`sync-locks` writes only the lock. If it finds an unresolved `Chart.lock` merge
conflict, it recreates that lock from the merged `Chart.yaml` and stages only the
resolved lock; ordinary regenerated locks remain unstaged. `make pull-develop`
uses this behavior after merging `origin/develop`, but stops rather than commits
when conflicts outside generated locks need manual resolution. If you need
`charts/` populated to render or install a chart locally, use
`make build-chart SERVICE=<name>` from [Working on a chart](#working-on-a-chart),
or `make build-helx-chart` for the umbrella; both vendor them.

If validation reports that `Chart.yaml` and `Chart.lock` "dependency
name/version/repository tuples differ", this prints exactly what is being
compared:

```bash
make locked-deps SERVICE=<name>
```

### Working on a service's image

Build it the way CI does:

```bash
make docker-build SERVICE=<name>
```

Bump `appVersion:` in the owning chart if you changed anything that reaches the
build context. The service's `.dockerignore` decides what that means, so if a
file never belongs in the image, add it there rather than asking for a CI
exception. Published image tags come from chart metadata (`v<appVersion>`), never
from commit messages or git tags. And if you bump `appVersion:`, you must also
bump `version:` in the owning chart.

### Pulling upstream updates

Most services are git subtrees:

```bash
make pull-user-mutator      # or pull-appstore, pull-ui, ... ; make help-subtrees lists them
make pull-remotes           # every subtree in sequence
```

`ambassador`, `pod-reaper`, and `resty` are not subtrees. Their charts were
vendored from subdirectories of `helxplatform/helx-chart` (`charts/<name>`),
which `git subtree` cannot map. Each records the upstream commit it has
incorporated in `services/<name>/UPSTREAM_COMMIT`, and a pull replays only the
upstream commits since then, so local divergence survives:

```bash
make check-vendored-sync                # how far behind each one is
make pull-vendored-chart NAME=resty     # or pull-vendored for all three
```

`resty` is deliberately ahead of upstream, so never replace it wholesale with
an upstream copy. `make help-subtrees` covers resolving a replay that conflicts.

After any upstream pull, run `validate-config`. An upstream chart version bump
leaves the umbrella pin stale, which is a failure this will catch.

### Working on the CI itself

**Pre-push tests** (`make ci-tests`) are required before pushing and run as part
of `make pre-push`. The **post-push suite** (`make ci-tests-all`) reruns those
same tests and adds the checks that can wait until CI, such as packaging and
rendering charts. You can run it locally before pushing if you want CI coverage:

```bash
make ci-tests-all
make ci-validate-everything
```

The post-push tests need Helm on `PATH`, but no cluster or registry credentials.

Workflow YAML itself is linted by `actionlint` in CI only — there is no local
target, since workflow files change rarely and CI gates them on every pull
request. If you are editing them often, `brew install actionlint` and run
`actionlint .github/workflows/*.yml` yourself; CI pins 1.7.12.

### Documenting a new target

When adding a new target, put a comment block directly above it, separated by a
blank line from whatever came before, whose first line names the target:

```make
##@ ci Building and inspecting one service

# docker-build SERVICE=<name>: Build one service image as CI builds it
# Further comment lines continue the description.
docker-build:
```

A block that does not open with `<target>:` is a note to whoever reads the
Makefile and stays out of the help. `##@ <topic> <title>` opens a section, and
`##>` emits a line verbatim; sections are buffered by title, so a target lands
in the right group no matter where it sits in the file. Comments cannot expand
`$(VARIABLES)`, so spell out anything a reader needs to see.

### Gotchas

- **Building some charts needs network.** `appstore` pulls `postgresql` from
  `charts.bitnami.com`, `helx-ldap` pulls `openldap-stack-ha` from a GitHub Pages
  repo, and `ldap-sync` pulls `postgres` from Docker Hub. Building the umbrella
  recurses into those, so it needs network too even though all of its own
  dependencies are in-tree.
- **`charts/` and `*.tgz` are generated.** They are gitignored; never commit them.
- **A published chart or image version is immutable.** Re-publishing the same
  version with different content fails the build rather than overwriting. Bump
  the version instead.
