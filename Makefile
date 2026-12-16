SHELL := /bin/bash
# 10MB
MAX_SUBTREE_BLOB_BYTES ?= 10000000

# Git remotes used by the services/ git subtrees.
APPSTORE_URL                    ?= https://github.com/helxplatform/appstore.git
APPSTORE_CHART_URL              ?= https://github.com/helxplatform/appstore-chart.git
APPSTORE_PREPULLER_URL          ?= https://github.com/helxplatform/appstore-prepuller.git
APPSTORE_SOCKETS_URL            ?= https://github.com/helxplatform/appstore-sockets.git
APPSTORE_SOCKETS_CHART_URL      ?= https://github.com/helxplatform/appstore-sockets-chart.git
HELX_LDAP_URL                   ?= https://github.com/helxplatform/helx-ldap.git
LDAP_SYNC_URL                   ?= https://github.com/helxplatform/ldap-sync.git
UI_URL                          ?= https://github.com/helxplatform/helx-ui.git
UI_CHART_URL                    ?= https://github.com/helxplatform/ui-chart.git
USER_MUTATOR_URL                ?= https://github.com/helxplatform/user-mutator.git

# Branches and prefixes used when the subtrees are added or pulled.
APPSTORE_PREFIX                 ?= services/appstore
APPSTORE_BRANCH                 ?= master
APPSTORE_CHART_PREFIX           ?= services/appstore/chart
APPSTORE_CHART_BRANCH           ?= main
APPSTORE_PREPULLER_PREFIX       ?= services/appstore-prepuller
APPSTORE_PREPULLER_BRANCH       ?= main
APPSTORE_SOCKETS_PREFIX         ?= services/appstore-sockets
APPSTORE_SOCKETS_BRANCH         ?= master
APPSTORE_SOCKETS_CHART_PREFIX   ?= services/appstore-sockets/chart
APPSTORE_SOCKETS_CHART_BRANCH   ?= master
HELX_LDAP_PREFIX                ?= services/helx-ldap
HELX_LDAP_BRANCH                ?= develop
LDAP_SYNC_PREFIX                ?= services/ldap-sync
LDAP_SYNC_BRANCH                ?= master
UI_PREFIX                       ?= services/ui
UI_BRANCH                       ?= develop
UI_CHART_PREFIX                 ?= services/ui/chart
UI_CHART_BRANCH                 ?= develop
USER_MUTATOR_PREFIX             ?= services/user-mutator
USER_MUTATOR_BRANCH             ?= develop

# The vendored charts are NOT subtrees: they come from subdirectories of one
# repo, so there is no prefix a `git subtree pull` could map. See the "Vendored
# chart updates" section below.
HELX_CHART_URL                  ?= https://github.com/helxplatform/helx-chart.git
HELX_CHART_BRANCH               ?= master
VENDORED_CHARTS                 ?= ambassador pod-reaper resty

# The project virtualenv is the default interpreter. System pip is often
# externally managed (PEP 668) and refuses to install, so a venv is not just
# tidiness. Set PYTHON=... to use your own interpreter and skip provisioning.
VENV                            ?= .venv
BOOTSTRAP_PYTHON                ?= python3
VENV_PYTHON                     := $(VENV)/bin/python
PYTHON                          ?= $(VENV_PYTHON)
CI_REQUIREMENTS                 := .github/requirements-ci.txt
VENV_STAMP                      := $(VENV)/.ci-requirements
# Auto-provision only when the default venv interpreter is in use.
PYTHON_READY                    := $(if $(filter $(VENV_PYTHON),$(PYTHON)),$(VENV_STAMP),)

CI_SCRIPT                       ?= .github/scripts/ci.py
BUILD_CHART                     ?= .github/scripts/helm-build-chart.sh
UMBRELLA_CHART                  ?= deploy/helm/helx-chart
COMMON_CHART                    ?= deploy/helm/helx-common/chart

# Defaults for the developer-facing targets. All are overridable on the command
# line.
BASE                            ?= develop
CHECK_VERSIONS_FLAGS            ?= --include-untracked
SERVICE                         ?=
HOOKS_PATH                      ?= .githooks

# Reject stale chart settings even when explicitly empty. Scope this check to
# choosing an umbrella chart: a leftover export need not block help or service work.
ifneq ($(filter build-helx-chart candidate-version helm-deploy-from-ghcr helm-deploy-from-local,$(MAKECMDGOALS)),)
override _retired_chart_settings := $(filter CHANNEL CHART_CHANNEL CHART_CHANNEL_COMMIT \
    CHART_CHANNEL_SERVICES CHART_IMAGE_TAG CHART_IMAGE_REGISTRY,$(.VARIABLES))
ifneq ($(_retired_chart_settings),)
$(error Unset retired setting(s): $(_retired_chart_settings). For local pins use SERVICES and TAG \
    (e.g. SERVICES=all TAG=develop-b27f1fa), optionally IMAGE_REGISTRY; the chart is <version>-local. \
    Drop the channel for develop, or deploy another published version with helm-deploy-from-ghcr CHART_VERSION=<version>)
endif
endif

# Local image builds. SERVICES selects managed images by component, including
# its variants. Unselected images keep their chart defaults.
# SERVICES=all stands in for every service that builds an image, so the whole
# list does not have to be typed out; it cannot be mixed with service names.
SERVICES                        ?=
# Every component in .github/ci/images.yaml, sorted. Deliberately recursive:
# it shells out only when SERVICES=all asks it to, and only while a recipe is
# being expanded, by which point $(PYTHON_READY) has built the venv.
ALL_IMAGE_SERVICES               = $(shell $(PYTHON) $(CI_SCRIPT) image-plan | cut -f1 | sort -u)
# The list every target below acts on: SERVICES, with all expanded.
RESOLVED_SERVICES                = $(if $(filter all,$(SERVICES)),$(ALL_IMAGE_SERVICES),$(SERVICES))
TAG                             ?= test-$(shell git rev-parse --short=7 HEAD 2>/dev/null)
# Registry the local image targets build, push, and pin against. Empty means
# the registry in .github/ci/images.yaml, which is Harbor. Set it to a base URL
# -- host, optional port, optional project path -- to use your own instead:
#   IMAGE_REGISTRY=myregistry.azurecr.io/helxplatform
#   IMAGE_REGISTRY=localhost:5000
# Images live under the registry's 'helxplatform' project, so an override
# that omits it warns -- loudly, but it still builds, in case you meant it.
# A localhost registry is exempt: those serve from their root by convention.
# Any http:// or https:// prefix is dropped, since an image reference has no
# scheme. Use the same value for build, push, and build-helx-chart, or the
# packaged chart will point somewhere the images were never pushed.
IMAGE_REGISTRY                  ?=
# Passed to every ci.py image-plan call, so one registry override reaches the
# build, load, and push targets identically.
IMAGE_PLAN_FLAGS                 = --services "$(RESOLVED_SERVICES)" \
                                   $(if $(IMAGE_REGISTRY),--registry "$(IMAGE_REGISTRY)")
# Architecture the local image targets build for. CI builds linux/amd64 only
# (.github/actions/build-service pins `platforms: linux/amd64`), so that is the
# default here too: without it, `docker build` on an Apple Silicon Mac produces
# a linux/arm64 image that dies with "exec format error" on an amd64 node.
# Override it when the target is not amd64 -- notably a local kind/minikube/k3d
# cluster on Apple Silicon, which wants IMAGE_PLATFORM=linux/arm64.
IMAGE_PLATFORM                  ?= linux/amd64
# Where the local chart targets leave packaged archives, next to a pointer file
# naming the archive each build produced. Only the local targets set this; CI
# reads the path out of $$GITHUB_OUTPUT and keeps using a scratch directory.
CHART_DIST                      ?= dist/charts
# The builder records the archive path under a stable name. Local deploy reads
# it rather than guessing a filename from this checkout's version or SERVICES.
UMBRELLA_PACKAGE_POINTER         = $(CHART_DIST)/.$(notdir $(UMBRELLA_CHART)).path
# Release the helm-deploy-* targets install or upgrade, and where they put it.
# An empty NAMESPACE means whatever namespace the current kubectl context
# selects; if the context selects none either, the deploy stops rather than
# assuming 'default'.
RELEASE                         ?= helx
NAMESPACE                       ?=
# Where helm-deploy-from-ghcr pulls the umbrella chart from, and which version.
# With no CHART_VERSION, predict the develop candidate from origin/develop,
# not from this checkout or a registry query. Fetch first; if that fails, warn
# and try the cached ref. An exact published version skips Git lookup entirely.
CHART_REGISTRY                  ?= oci://ghcr.io/helxplatform/helm-charts
CHART_VERSION                   ?=
# The host alone -- ghcr.io for the default -- since Helm logs in to a host,
# not a chart URL, and keeps one login per host.
CHART_REGISTRY_HOST              = $(firstword $(subst /, ,$(patsubst oci://%,%,$(CHART_REGISTRY))))
# Values files for the helm-deploy-* targets, space separated; each is passed
# as one -f. These are applied after LOCAL_VALUES_FILE's, so they win on any
# shared key.
VALUES                          ?=
# Untracked list of local values files, one path per line. A relative path is
# relative to the repository root, and a leading ~/ is expanded to $$HOME --
# the shell never sees these paths, so nothing else expands for them. Blank
# lines and # comments are ignored. Missing entries warn and ask before
# deploying rather than silently leaving values out.
LOCAL_VALUES_FILE               ?= deploy/local-dev/local-values-files.env
# Answer that confirmation prompt -- and the one uninstall-release always
# asks -- in advance, for a non-interactive run.
ASSUME_YES                      ?=
# Anything else to hand Helm, e.g. HELM_FLAGS="--dry-run --debug"
HELM_FLAGS                      ?=
# What uninstall-release deletes once the release itself is gone. Helm's
# uninstall leaves every one of these behind: the Secrets are chart-managed and
# annotated helm.sh/resource-policy: keep, the appstore and user storage claims
# carry that same annotation, and the data-* claims come from StatefulSet
# volumeClaimTemplates, which Helm never owned in the first place. Names the
# charts build out of the release name are written with $(RELEASE); the rest are
# fixed by whichever chart creates them. Set either variable empty to leave that
# kind of resource alone. The shared user storage claim stdnfs is deliberately
# not in the default: it holds every user's home directory, so deleting it has
# to be asked for by name, e.g. UNINSTALL_PVCS="stdnfs ...".
UNINSTALL_PVCS                  ?= appstore-postgresql-pvc \
                                   data-$(RELEASE)-postgresql-0 \
                                   data-$(RELEASE)-ldap-sync-postgres-0 \
                                   data-openldap-0
UNINSTALL_SECRETS               ?= $(RELEASE)-appstore-secrets \
                                   $(RELEASE)-appstore-sockets \
                                   $(RELEASE)-ldap-sync-secrets \
                                   $(RELEASE)-user-mutator-ldap-password \
                                   $(RELEASE)-user-mutator-tls \
                                   $(RELEASE)-postgresql \
                                   openldap-credentials \
                                   pgadmin-env
# make help and its topic targets are generated from the comments above each
# target, so documentation cannot drift from what it documents. See the header
# of $(HELP_AWK) for the markers involved.
HELP_AWK                         = deploy/local-dev/make-help.awk
THIS_MAKEFILE                    = $(firstword $(MAKEFILE_LIST))
# auto picks whichever of kind, minikube, or k3d is installed.
CLUSTER_TOOL                    ?= auto
CLUSTER_NAME                    ?=

.DEFAULT_GOAL := help

# Every target here mutates the same git repository -- the index lock,
# FETCH_HEAD, and subtree merges are all shared -- so nothing in this file is
# safe to run concurrently. GNU make 3.81 (the make macOS ships) ignores any
# prerequisites given to .NOTPARALLEL and serializes the whole file regardless,
# so this is stated bare: it is exactly what already happens, and it keeps the
# same meaning on make 4.4+, where a prerequisite list would silently narrow it
# to only the listed targets' prerequisites.
.NOTPARALLEL:

.PHONY: help help-subtrees help-ci help-build help-local-dev help-locks help-all-vars \
        setup add-remotes add-subtrees \
        add-subtree-appstore \
        add-subtree-appstore-chart \
        add-subtree-appstore-prepuller \
        add-subtree-appstore-sockets \
        add-subtree-appstore-sockets-chart \
        add-subtree-helx-ldap \
        add-subtree-ldap-sync \
        add-subtree-ui \
        add-subtree-ui-chart \
        add-subtree-user-mutator \
        pull-appstore \
        pull-appstore-chart \
        pull-appstore-prepuller \
        pull-appstore-sockets \
        pull-appstore-sockets-chart \
        pull-helx-ldap \
        pull-ldap-sync \
        pull-ui \
        pull-ui-chart \
        pull-user-mutator \
        pull-remotes pull-subtree \
        check-subtree-sync \
        add-vendored-remote \
        check-vendored-sync \
        pull-vendored-chart \
        pull-vendored \
        update-vendored-chart-stamp \
        pull-develop \
        sync-locks \
        sync-helx-lock \
        check-locks \
        ci-pip-install \
        ci-validate-everything \
        ci-check-versions \
        ci-tests ci-tests-all \
        build-chart \
        locked-deps \
        candidate-version \
        build-helx-chart \
        build-common-chart \
        build-helx-images \
        load-helx-images \
        push-helx-images \
        helm-deploy-from-local \
        chart-registry-login \
        helm-deploy-from-ghcr \
        uninstall-release \
        docker-build \
        pre-push \
        install-hooks

#help: Show repository setup and index the other help topics
help:
	@echo 'HeLx monorepo. Targets are grouped by topic; run the help target'
	@echo 'for a group to see what it contains.'
	@echo
	@awk -f $(HELP_AWK) -v topic=setup $(THIS_MAKEFILE)
	@echo
	@echo 'More help:'
	@echo '  make help-subtrees    Pulling service subtrees, mirroring vendored charts'
	@echo '  make help-ci          Checks that mirror CI'
	@echo '  make help-build       Building and inspecting service charts and images'
	@echo '  make help-local-dev   Deploying local builds or GHCR candidates, tearing down'
	@echo '  make help-locks       Regenerating and verifying Chart.lock files'
	@echo '  make help-all-vars    Every variable those targets accept'

#help-subtrees: Show the subtree pull targets
help-subtrees:
	@awk -f $(HELP_AWK) -v topic=subtrees $(THIS_MAKEFILE)
	@echo
	@echo 'Every variable these accept: make help-all-vars'

#help-ci: Show the CI-shaped checks
help-ci:
	@awk -f $(HELP_AWK) -v topic=ci $(THIS_MAKEFILE)
	@echo
	@echo 'Every variable these accept: make help-all-vars'

#help-build: Show service chart and image build/inspection targets
help-build:
	@awk -f $(HELP_AWK) -v topic=build $(THIS_MAKEFILE)
	@echo
	@echo 'Every variable these accept: make help-all-vars'

#help-local-dev: Show the local image build, deployment, and teardown flow
help-local-dev:
	@awk -f $(HELP_AWK) -v topic=local-dev $(THIS_MAKEFILE)
	@echo
	@echo 'Every variable these accept: make help-all-vars'

#help-locks: Show Chart.lock maintenance
help-locks:
	@awk -f $(HELP_AWK) -v topic=locks $(THIS_MAKEFILE)
	@echo
	@echo 'Every variable these accept: make help-all-vars'

#help-all-vars: Show every variable the targets accept
help-all-vars:
	@echo 'Environment variables:'
	@echo '  PYTHON=<path>            Interpreter to use.'
	@echo '                           Default: $(VENV_PYTHON); skips venv setup.'
	@echo '  VENV=<dir>               Virtualenv location. Default: .venv.'
	@echo '  BOOTSTRAP_PYTHON=<path>  Python used to create the virtualenv.'
	@echo '                           Default: python3.'
	@echo '  SERVICE=<name>           Required by per-service targets (make help-build).'
	@echo '  SERVICES="a b"           Components whose managed images get pinned.'
	@echo '  SERVICES=all             Every service that builds an image.'
	@echo '  TAG=<tag>                Image tag to build, push, and pin.'
	@echo '                           Default: test-<short-sha>.'
	@echo '  IMAGE_REGISTRY=<url>     Registry to build, push, and pin against.'
	@echo '                           Default: Harbor.'
	@echo '  IMAGE_PLATFORM=<arch>    Architecture to build for. Default: linux/amd64.'
	@echo '  CLUSTER_TOOL=<tool>      kind, minikube, k3d, or auto. Default: auto.'
	@echo '  CLUSTER_NAME=<name>      Cluster to load into when the tool needs it.'
	@echo '  RELEASE=<name>           Release the helm-deploy-* targets install or upgrade.'
	@echo '                           Default: helx; required by uninstall-release.'
	@echo '  NAMESPACE=<ns>           Namespace to deploy into or uninstall from.'
	@echo '                           Default: current kubectl context namespace.'
	@echo '  CHART_VERSION=<version>  Umbrella version helm-deploy-from-ghcr deploys.'
	@echo '                           Default: develop candidate from origin/develop.'
	@echo '  CHART_REGISTRY=<oci-url> Where helm-deploy-from-ghcr pulls the umbrella;'
	@echo '                           chart-registry-login logs in to its host.'
	@echo '                           Default: oci://ghcr.io/helxplatform/helm-charts.'
	@echo '  VALUES="a.yaml b.yaml"   Extra helm-deploy-* values files, applied last.'
	@echo '  LOCAL_VALUES_FILE=<f>    Untracked file containing list of values files to use'
	@echo '                             when deploying, one path per line.'
	@echo '  UNINSTALL_PVCS="a b"     Claims uninstall-release deletes after uninstall.'
	@echo '  UNINSTALL_SECRETS="a"    Secrets uninstall-release also deletes.'
	@echo '  ASSUME_YES=1             Skip confirmation prompts.'
	@echo '  HELP_WIDTH=<columns>     Width make help wraps to.'
	@echo '                           Default: the terminal width (60-120), else 80.'
	@echo '  HELM_FLAGS=<flags>       Extra Helm arguments, e.g. --dry-run --debug.'
	@echo '  CHART_DIST=<dir>         Where packaged charts land. Default: dist/charts.'
	@echo '  BASE=<ref>               Base revision for ci-check-versions.'
	@echo '                           Default: develop.'
	@echo '  CHECK_VERSIONS_FLAGS=    Extra flags for ci-check-versions.'
	@echo '  HOOKS_PATH=<path>        Git hooks directory. Default: .githooks.'
	@echo '  FORCE=1                  Let chart mirrors overwrite uncommitted work.'
	@echo
	@echo 'Subtree configuration (defaults are at the top of this Makefile):'
	@echo '  MAX_SUBTREE_BLOB_BYTES=<bytes>         Maximum incoming subtree file size.'
	@echo '  REMOTE=<name>                          Required by pull-subtree.'
	@echo '  PREFIX=<path>                          Required by pull-subtree.'
	@echo '  BRANCH=<branch>                        Required by pull-subtree.'
	@echo '  APPSTORE_URL=<url>                     appstore remote URL.'
	@echo '  APPSTORE_PREFIX=<path>                 appstore local subtree path.'
	@echo '  APPSTORE_BRANCH=<branch>               appstore branch to pull.'
	@echo '  APPSTORE_CHART_URL=<url>               appstore-chart remote URL.'
	@echo '  APPSTORE_CHART_PREFIX=<path>           appstore-chart local subtree path.'
	@echo '  APPSTORE_CHART_BRANCH=<branch>         appstore-chart branch to pull.'
	@echo '  APPSTORE_PREPULLER_URL=<url>           appstore-prepuller remote URL.'
	@echo '  APPSTORE_PREPULLER_PREFIX=<path>       appstore-prepuller local subtree path.'
	@echo '  APPSTORE_PREPULLER_BRANCH=<branch>     appstore-prepuller branch to pull.'
	@echo '  APPSTORE_SOCKETS_URL=<url>             appstore-sockets remote URL.'
	@echo '  APPSTORE_SOCKETS_PREFIX=<path>         appstore-sockets local subtree path.'
	@echo '  APPSTORE_SOCKETS_BRANCH=<branch>       appstore-sockets branch to pull.'
	@echo '  APPSTORE_SOCKETS_CHART_URL=<url>       appstore-sockets-chart remote URL.'
	@echo '  APPSTORE_SOCKETS_CHART_PREFIX=<path>   appstore-sockets-chart subtree path.'
	@echo '  APPSTORE_SOCKETS_CHART_BRANCH=<branch> appstore-sockets-chart branch to pull.'
	@echo '  HELX_LDAP_URL=<url>                    helx-ldap remote URL.'
	@echo '  HELX_LDAP_PREFIX=<path>                helx-ldap local subtree path.'
	@echo '  HELX_LDAP_BRANCH=<branch>              helx-ldap branch to pull.'
	@echo '  LDAP_SYNC_URL=<url>                    ldap-sync remote URL.'
	@echo '  LDAP_SYNC_PREFIX=<path>                ldap-sync local subtree path.'
	@echo '  LDAP_SYNC_BRANCH=<branch>              ldap-sync branch to pull.'
	@echo '  UI_URL=<url>                           UI remote URL.'
	@echo '  UI_PREFIX=<path>                       UI local subtree path.'
	@echo '  UI_BRANCH=<branch>                     UI branch to pull.'
	@echo '  UI_CHART_URL=<url>                     UI chart remote URL.'
	@echo '  UI_CHART_PREFIX=<path>                 UI chart local subtree path.'
	@echo '  UI_CHART_BRANCH=<branch>               UI chart branch to pull.'
	@echo '  USER_MUTATOR_URL=<url>                 user-mutator remote URL.'
	@echo '  USER_MUTATOR_PREFIX=<path>             user-mutator local subtree path.'
	@echo '  USER_MUTATOR_BRANCH=<branch>           user-mutator branch to pull.'
	@echo '  RECORD=1                  check-subtree-sync prints MIGRATION.md rows.'
	@echo
	@echo 'Vendored chart configuration (ambassador, pod-reaper, resty):'
	@echo '  HELX_CHART_URL=<url>      helx-chart remote URL.'
	@echo '  HELX_CHART_BRANCH=<b>     helx-chart branch. Default: master.'
	@echo '  VENDORED_CHARTS=<names>   Charts vendored from helx-chart subdirectories.'
	@echo '  NAME=<chart>              Required by the single-chart targets.'
	@echo '  COMMIT=<sha>              Optional override for update-vendored-chart-stamp.'
	@echo '  STRICT=1                  Make check-vendored-sync exit non-zero when'
	@echo '                            anything is behind. For CI; off by default.'
	@echo
	@echo 'Target groups: make help'

##@ setup Repository setup
# setup: Provision Python tooling, add all remotes and missing service subtrees,
# plus install git hooks. [PYTHON, VENV, *_URL, *_PREFIX, *_BRANCH
# (APPSTORE_URL, LDAP_SYNC_BRANCH, etc.), HOOKS_PATH]
setup: $(PYTHON_READY) add-subtrees install-hooks

# ensure-remote: Add a remote, or verify that an existing one has the expected
# URL. Either way, stop it fetching tags: the upstream repos have their own v*
# tags (e.g. helx-ui v6.4.4) that only clutter the clone; check-versions ignores
# them, since they carry no umbrella chart. A clone that already has them can
# drop them with:
# git tag -l | sort | comm -23 - <(git ls-remote --tags origin |
#   sed 's#.*refs/tags/##;s#\^{}##' | sort -u) | xargs -r git tag -d
define ensure-remote
	@if git remote get-url "$(1)" >/dev/null 2>&1; then \
		if test "$$(git remote get-url "$(1)")" != "$(2)"; then \
			echo "Remote $(1) already exists with an unexpected URL:"; \
			git remote get-url "$(1)"; \
			echo "Expected: $(2)"; \
			exit 1; \
		fi; \
		echo "Remote $(1) already exists"; \
	else \
		echo "Adding remote $(1) -> $(2)"; \
		git remote add "$(1)" "$(2)"; \
	fi; \
	git config "remote.$(1).tagOpt" --no-tags
endef

# check-incoming: Refuse to pull a subtree whose incoming tree has oversized
# files.
# $(1)=remote  $(2)=branch
define check-incoming
	@git fetch -q "$(1)" "$(2)"; \
	oversized=$$(git ls-tree -r -l FETCH_HEAD | awk -v m=$(MAX_SUBTREE_BLOB_BYTES) '$$4 > m {printf "    %10d  %s\n", $$4, $$5}'); \
	if [ -n "$$oversized" ]; then \
		echo "REFUSING to pull $(1)/$(2) -- incoming tree has files over $(MAX_SUBTREE_BLOB_BYTES) bytes:"; \
		echo "$$oversized"; \
		echo "  Fix upstream (git rm + .gitignore), then retry."; \
		exit 1; \
	fi
endef

# add-remotes: Add or verify all remotes needed by the service subtrees. [*_URL]
add-remotes:
	$(call ensure-remote,appstore,$(APPSTORE_URL))
	$(call ensure-remote,appstore-chart,$(APPSTORE_CHART_URL))
	$(call ensure-remote,appstore-prepuller,$(APPSTORE_PREPULLER_URL))
	$(call ensure-remote,appstore-sockets,$(APPSTORE_SOCKETS_URL))
	$(call ensure-remote,appstore-sockets-chart,$(APPSTORE_SOCKETS_CHART_URL))
	$(call ensure-remote,helx-ldap,$(HELX_LDAP_URL))
	$(call ensure-remote,ldap-sync,$(LDAP_SYNC_URL))
	$(call ensure-remote,ui,$(UI_URL))
	$(call ensure-remote,ui-chart,$(UI_CHART_URL))
	$(call ensure-remote,user-mutator,$(USER_MUTATOR_URL))

# add-subtree: Add a subtree unless its prefix is already present.
define add-subtree
	@if test -e "$(1)"; then \
		echo "Subtree $(1) already exists; skipping"; \
	else \
		echo "Adding $(2)/$(3) at $(1)"; \
		git subtree add --prefix="$(1)" "$(2)" "$(3)"; \
	fi
endef

# add-subtrees: Add all missing service subtrees. [*_URL, *_PREFIX, *_BRANCH]
add-subtrees: add-remotes \
	add-subtree-appstore \
	add-subtree-appstore-chart \
	add-subtree-appstore-prepuller \
	add-subtree-appstore-sockets \
	add-subtree-appstore-sockets-chart \
	add-subtree-helx-ldap \
	add-subtree-ldap-sync \
	add-subtree-ui \
	add-subtree-ui-chart \
	add-subtree-user-mutator

##@ subtrees Adding a single subtree
# add-subtree-appstore: Add the appstore subtree.
# [APPSTORE_URL, APPSTORE_PREFIX, APPSTORE_BRANCH]
add-subtree-appstore: add-remotes
	$(call add-subtree,$(APPSTORE_PREFIX),appstore,$(APPSTORE_BRANCH))

# add-subtree-appstore-chart: Add the appstore Helm chart subtree.
# [APPSTORE_CHART_URL, APPSTORE_CHART_PREFIX, APPSTORE_CHART_BRANCH]
add-subtree-appstore-chart: add-remotes
	$(call add-subtree,$(APPSTORE_CHART_PREFIX),appstore-chart,$(APPSTORE_CHART_BRANCH))

# add-subtree-appstore-prepuller: Add the appstore-prepuller subtree.
# [APPSTORE_PREPULLER_URL, APPSTORE_PREPULLER_PREFIX,
#  APPSTORE_PREPULLER_BRANCH]
add-subtree-appstore-prepuller: add-remotes
	$(call add-subtree,$(APPSTORE_PREPULLER_PREFIX),appstore-prepuller,$(APPSTORE_PREPULLER_BRANCH))

# add-subtree-appstore-sockets: Add the appstore-sockets subtree.
# [APPSTORE_SOCKETS_URL, APPSTORE_SOCKETS_PREFIX,
#  APPSTORE_SOCKETS_BRANCH]
add-subtree-appstore-sockets: add-remotes
	$(call add-subtree,$(APPSTORE_SOCKETS_PREFIX),appstore-sockets,$(APPSTORE_SOCKETS_BRANCH))

# add-subtree-appstore-sockets-chart: Add the appstore-sockets Helm chart
# subtree.
# [APPSTORE_SOCKETS_CHART_URL, APPSTORE_SOCKETS_CHART_PREFIX,
#  APPSTORE_SOCKETS_CHART_BRANCH]
add-subtree-appstore-sockets-chart: add-remotes
	$(call add-subtree,$(APPSTORE_SOCKETS_CHART_PREFIX),appstore-sockets-chart,$(APPSTORE_SOCKETS_CHART_BRANCH))

# add-subtree-helx-ldap: Add the helx-ldap subtree.
# [HELX_LDAP_URL, HELX_LDAP_PREFIX, HELX_LDAP_BRANCH]
add-subtree-helx-ldap: add-remotes
	$(call add-subtree,$(HELX_LDAP_PREFIX),helx-ldap,$(HELX_LDAP_BRANCH))

# add-subtree-ldap-sync: Add the ldap-sync subtree.
# [LDAP_SYNC_URL, LDAP_SYNC_PREFIX, LDAP_SYNC_BRANCH]
add-subtree-ldap-sync: add-remotes
	$(call add-subtree,$(LDAP_SYNC_PREFIX),ldap-sync,$(LDAP_SYNC_BRANCH))

# add-subtree-ui: Add the UI subtree. [UI_URL, UI_PREFIX, UI_BRANCH]
add-subtree-ui: add-remotes
	$(call add-subtree,$(UI_PREFIX),ui,$(UI_BRANCH))

# add-subtree-ui-chart: Add the UI Helm chart subtree.
# [UI_CHART_URL, UI_CHART_PREFIX, UI_CHART_BRANCH]
add-subtree-ui-chart: add-remotes
	$(call add-subtree,$(UI_CHART_PREFIX),ui-chart,$(UI_CHART_BRANCH))

# add-subtree-user-mutator: Add the user-mutator subtree.
# [USER_MUTATOR_URL, USER_MUTATOR_PREFIX, USER_MUTATOR_BRANCH]
add-subtree-user-mutator: add-remotes
	$(call add-subtree,$(USER_MUTATOR_PREFIX),user-mutator,$(USER_MUTATOR_BRANCH))

##@ subtrees Subtree updates
# pull-subtree REMOTE=<remote> PREFIX=<path> BRANCH=<branch>: Pull one
# configured subtree. [MAX_SUBTREE_BLOB_BYTES]
pull-subtree: add-remotes
	@if test -z "$(REMOTE)" || test -z "$(PREFIX)" || test -z "$(BRANCH)"; then \
		echo "Usage: make pull-subtree REMOTE=<remote> PREFIX=<path> BRANCH=<branch>"; \
		exit 1; \
	fi
	$(call check-incoming,$(REMOTE),$(BRANCH))
	git subtree pull --prefix="$(PREFIX)" "$(REMOTE)" "$(BRANCH)"

# pull-appstore: Pull the latest configured appstore branch into its subtree.
# [APPSTORE_URL, APPSTORE_PREFIX, APPSTORE_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-appstore: add-remotes
	$(call check-incoming,appstore,$(APPSTORE_BRANCH))
	git subtree pull --prefix="$(APPSTORE_PREFIX)" appstore "$(APPSTORE_BRANCH)"

# pull-appstore-chart: Pull the latest configured appstore chart branch.
# [APPSTORE_CHART_URL, APPSTORE_CHART_PREFIX, APPSTORE_CHART_BRANCH,
#  MAX_SUBTREE_BLOB_BYTES]
pull-appstore-chart: add-remotes
	$(call check-incoming,appstore-chart,$(APPSTORE_CHART_BRANCH))
	git subtree pull --prefix="$(APPSTORE_CHART_PREFIX)" appstore-chart "$(APPSTORE_CHART_BRANCH)"

# pull-appstore-prepuller: Pull the latest configured appstore-prepuller
# branch. [APPSTORE_PREPULLER_URL, APPSTORE_PREPULLER_PREFIX,
#  APPSTORE_PREPULLER_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-appstore-prepuller: add-remotes
	$(call check-incoming,appstore-prepuller,$(APPSTORE_PREPULLER_BRANCH))
	git subtree pull --prefix="$(APPSTORE_PREPULLER_PREFIX)" appstore-prepuller "$(APPSTORE_PREPULLER_BRANCH)"

# pull-appstore-sockets: Pull the latest configured appstore-sockets branch.
# [APPSTORE_SOCKETS_URL, APPSTORE_SOCKETS_PREFIX,
#  APPSTORE_SOCKETS_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-appstore-sockets: add-remotes
	$(call check-incoming,appstore-sockets,$(APPSTORE_SOCKETS_BRANCH))
	git subtree pull --prefix="$(APPSTORE_SOCKETS_PREFIX)" appstore-sockets "$(APPSTORE_SOCKETS_BRANCH)"

# pull-appstore-sockets-chart: Pull the latest configured appstore-sockets
# chart branch. [APPSTORE_SOCKETS_CHART_URL, APPSTORE_SOCKETS_CHART_PREFIX,
#  APPSTORE_SOCKETS_CHART_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-appstore-sockets-chart: add-remotes
	$(call check-incoming,appstore-sockets-chart,$(APPSTORE_SOCKETS_CHART_BRANCH))
	git subtree pull --prefix="$(APPSTORE_SOCKETS_CHART_PREFIX)" appstore-sockets-chart "$(APPSTORE_SOCKETS_CHART_BRANCH)"

# pull-helx-ldap: Pull the latest configured helx-ldap branch into its subtree.
# [HELX_LDAP_URL, HELX_LDAP_PREFIX, HELX_LDAP_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-helx-ldap: add-remotes
	$(call check-incoming,helx-ldap,$(HELX_LDAP_BRANCH))
	git subtree pull --prefix="$(HELX_LDAP_PREFIX)" helx-ldap "$(HELX_LDAP_BRANCH)"

# pull-ldap-sync: Pull the latest configured ldap-sync branch.
# [LDAP_SYNC_URL, LDAP_SYNC_PREFIX, LDAP_SYNC_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-ldap-sync: add-remotes
	$(call check-incoming,ldap-sync,$(LDAP_SYNC_BRANCH))
	git subtree pull --prefix="$(LDAP_SYNC_PREFIX)" ldap-sync "$(LDAP_SYNC_BRANCH)"

# pull-ui: Pull the latest configured UI branch into its subtree.
# [UI_URL, UI_PREFIX, UI_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-ui: add-remotes
	$(call check-incoming,ui,$(UI_BRANCH))
	git subtree pull --prefix="$(UI_PREFIX)" ui "$(UI_BRANCH)"

# pull-ui-chart: Pull the latest configured UI chart branch.
# [UI_CHART_URL, UI_CHART_PREFIX, UI_CHART_BRANCH, MAX_SUBTREE_BLOB_BYTES]
pull-ui-chart: add-remotes
	$(call check-incoming,ui-chart,$(UI_CHART_BRANCH))
	git subtree pull --prefix="$(UI_CHART_PREFIX)" ui-chart "$(UI_CHART_BRANCH)"

# pull-user-mutator: Pull the latest configured user-mutator branch.
# [USER_MUTATOR_URL, USER_MUTATOR_PREFIX, USER_MUTATOR_BRANCH,
#  MAX_SUBTREE_BLOB_BYTES]
pull-user-mutator: add-remotes
	$(call check-incoming,user-mutator,$(USER_MUTATOR_BRANCH))
	git subtree pull --squash --prefix="$(USER_MUTATOR_PREFIX)" user-mutator "$(USER_MUTATOR_BRANCH)"

# pull-remotes: Pull every configured service subtree in sequence.
# [*_URL, *_PREFIX, *_BRANCH, MAX_SUBTREE_BLOB_BYTES, FORCE]
pull-remotes: pull-appstore \
	pull-appstore-chart \
	pull-appstore-prepuller \
	pull-appstore-sockets \
	pull-appstore-sockets-chart \
	pull-helx-ldap \
	pull-ldap-sync \
	pull-ui \
	pull-ui-chart \
	pull-user-mutator

# The subtree map: <prefix>:<remote>:<branch>:<mode>, one record per subtree.
# mode=merge  pull-<name> merges upstream, so its commits become ancestors and
#             reachability from HEAD answers whether the prefix is current.
# mode=squash pull-<name> collapses upstream into a single commit, so no
#             upstream commit is ever an ancestor. The git-subtree-split
#             trailer on the newest squash commit is the only record of what
#             was taken, and reachability would report a permanent false gap.
SUBTREE_MAP = \
	services/appstore:appstore:$(APPSTORE_BRANCH):merge \
	services/appstore/chart:appstore-chart:$(APPSTORE_CHART_BRANCH):merge \
	services/appstore-prepuller:appstore-prepuller:$(APPSTORE_PREPULLER_BRANCH):merge \
	services/appstore-sockets:appstore-sockets:$(APPSTORE_SOCKETS_BRANCH):merge \
	services/appstore-sockets/chart:appstore-sockets-chart:$(APPSTORE_SOCKETS_CHART_BRANCH):merge \
	services/helx-ldap:helx-ldap:$(HELX_LDAP_BRANCH):merge \
	services/ldap-sync:ldap-sync:$(LDAP_SYNC_BRANCH):merge \
	services/ui:ui:$(UI_BRANCH):merge \
	services/ui/chart:ui-chart:$(UI_CHART_BRANCH):merge \
	services/user-mutator:user-mutator:$(USER_MUTATOR_BRANCH):squash

# check-subtree-sync: Report whether each subtree still matches the branch it
# tracks. Read-only: it fetches and compares, and never merges or edits files.
# Exits non-zero if any subtree is behind, so it can gate the monorepo cutover.
# RECORD=1 prints MIGRATION.md table rows instead of the status report.
# [*_BRANCH, RECORD]
check-subtree-sync: add-remotes
	@set -euo pipefail; \
	rc=0; \
	if test -n "$(RECORD)"; then \
		printf '| %s | %s | %s | %s | %s |\n' prefix repo branch commit mode; \
		printf '| %s | %s | %s | %s | %s |\n' --- --- --- --- ---; \
	else \
		printf '%-34s %-30s %s\n' PREFIX TRACKS STATUS; \
	fi; \
	for rec in $(SUBTREE_MAP); do \
		prefix=$${rec%%:*}; rest=$${rec#*:}; \
		remote=$${rest%%:*}; rest=$${rest#*:}; \
		branch=$${rest%%:*}; mode=$${rest##*:}; \
		if ! git fetch -q "$$remote" "$$branch" 2>/dev/null; then \
			printf '%-34s %-30s %s\n' "$$prefix" "$$remote/$$branch" "FETCH FAILED"; \
			rc=1; continue; \
		fi; \
		up=$$(git rev-parse FETCH_HEAD); \
		if test "$$mode" = squash; then \
			got=$$(git log --grep="git-subtree-dir: $$prefix\$$" --format='%B' -50 \
				| sed -n 's/^git-subtree-split: //p' | head -1); \
			if test "$$got" = "$$up"; then status='in sync'; else status='BEHIND'; fi; \
		else \
			n=$$(git rev-list --count --no-merges "HEAD..$$up"); \
			if test "$$n" = 0; then status='in sync'; else status="BEHIND $$n"; fi; \
		fi; \
		if test "$$status" != 'in sync'; then rc=1; fi; \
		if test -n "$(RECORD)"; then \
			repo=$$(git config --get "remote.$$remote.url" \
				| sed -e 's#.*github\.com[:/]##' -e 's#\.git$$##'); \
			printf '| %s | %s | %s | %s | %s |\n' \
				"$$prefix" "$$repo" "$$branch" "$$(git rev-parse --short "$$up")" "$$mode"; \
		else \
			printf '%-34s %-30s %s\n' "$$prefix" "$$remote/$$branch" "$$status"; \
		fi; \
	done; \
	exit $$rc

##@ subtrees Vendored chart updates
# ambassador, pod-reaper, and resty come from SUBDIRECTORIES of the helx-chart
# repo (charts/<name>), not from a repo root. `git subtree pull` maps a remote
# root onto a prefix, so it cannot track them and they are absent from
# SUBTREE_MAP. They are vendored instead: services/<name>/UPSTREAM_COMMIT
# records the upstream commit whose changes are already incorporated, and a
# pull replays only the range since that commit. That is what keeps local
# divergence alive -- resty is deliberately ahead of upstream and must never be
# overwritten wholesale.

# require-vendored: the per-chart targets need NAME=<name>.
define require-vendored
	@if test -z "$(NAME)"; then \
		echo "NAME is required, for example: make $@ NAME=ambassador"; \
		echo "Vendored charts:"; for n in $(VENDORED_CHARTS); do echo "  $$n"; done; \
		exit 1; \
	fi; \
	case " $(VENDORED_CHARTS) " in \
		*" $(NAME) "*) ;; \
		*) echo "$(NAME) is not vendored from helx-chart. Vendored charts:"; \
		   for n in $(VENDORED_CHARTS); do echo "  $$n"; done; exit 1;; \
	esac; \
	if test ! -f "services/$(NAME)/UPSTREAM_COMMIT"; then \
		echo "services/$(NAME)/UPSTREAM_COMMIT is missing; it records the commit to replay from."; \
		exit 1; \
	fi
endef

# add-vendored-remote: Add or verify the remote the vendored charts come from.
# [HELX_CHART_URL]
add-vendored-remote:
	$(call ensure-remote,helx-chart,$(HELX_CHART_URL))

# check-vendored-sync: Report whether each vendored chart still matches the
# upstream subdirectory it was taken from. Read-only: it fetches and compares,
# and never merges or edits files. Succeeds even when a chart is behind, so it
# reads as the status report it is; STRICT=1 exits non-zero instead, for a
# caller that wants to gate on it (no workflow runs this target). "local edits"
# means the chart also differs from upstream at its recorded commit, so a pull
# may conflict; it is the expected state for resty. Like check-versions, this
# compares committed content, so an uncommitted or staged chart edit is
# invisible to it.
# [HELX_CHART_URL, HELX_CHART_BRANCH, VENDORED_CHARTS, STRICT]
check-vendored-sync: add-vendored-remote
	@set -euo pipefail; \
	rc=0; behind=''; unfinished=''; broken=''; \
	git fetch -q helx-chart "$(HELX_CHART_BRANCH)"; \
	up=$$(git rev-parse FETCH_HEAD); \
	printf '%-34s %-36s %s\n' PREFIX TRACKS STATUS; \
	for name in $(VENDORED_CHARTS); do \
		prefix="services/$$name/chart"; \
		record="services/$$name/UPSTREAM_COMMIT"; \
		tracks="helx-chart/$(HELX_CHART_BRANCH):charts/$$name"; \
		if test ! -f "$$record"; then \
			printf '%-34s %-36s %s\n' "$$prefix" "$$tracks" 'NO RECORD'; \
			rc=1; broken="$$broken $$name"; continue; \
		fi; \
		old=$$(sed -n 's/^upstream:[[:space:]]*//p' "$$record" | head -1); \
		if grep -q '^pending:' "$$record"; then \
			printf '%-34s %-36s %s\n' "$$prefix" "$$tracks" 'REPLAY UNFINISHED'; \
			rc=1; unfinished="$$unfinished $$name"; continue; \
		fi; \
		if test -z "$$old"; then \
			printf '%-34s %-36s %s\n' "$$prefix" "$$tracks" 'NO COMMIT RECORDED'; \
			rc=1; broken="$$broken $$name"; continue; \
		fi; \
		n=$$(git rev-list --count "$$old..$$up" -- "charts/$$name"); \
		if test "$$n" = 0; then status='in sync'; \
		else status="BEHIND $$n"; rc=1; behind="$$behind $$name"; fi; \
		if ! git diff --quiet "$$old:charts/$$name" "HEAD:$$prefix"; then \
			status="$$status (local edits)"; \
		fi; \
		printf '%-34s %-36s %s\n' "$$prefix" "$$tracks" "$$status"; \
	done; \
	if test "$$rc" -ne 0; then \
		echo; \
		echo "Not everything is current:"; \
		for name in $$behind; do \
			echo "  $$name is behind:  make pull-vendored-chart NAME=$$name"; \
		done; \
		for name in $$unfinished; do \
			echo "  $$name has a replay to finish: resolve the markers in"; \
			echo "      services/$$name/chart, then make update-vendored-chart-stamp NAME=$$name"; \
		done; \
		for name in $$broken; do \
			echo "  $$name has an unusable services/$$name/UPSTREAM_COMMIT; fix it by hand"; \
		done; \
		if test -n "$(STRICT)"; then \
			echo; \
			echo "STRICT=1, so this exits non-zero and make prints \"Error 1\"."; \
			echo "That is the report's verdict, not a failure to run it."; \
			exit $$rc; \
		fi; \
	fi; \
	exit 0

# pull-vendored-chart: Replay the upstream changes to charts/<NAME> onto
# services/<NAME>/chart and stamp the new commit into its UPSTREAM_COMMIT.
# The replay is three-way, so a hunk already present is skipped and a genuine
# clash is left as conflict markers rather than silently discarding local work.
# [NAME, HELX_CHART_URL, HELX_CHART_BRANCH, MAX_SUBTREE_BLOB_BYTES, FORCE]
pull-vendored-chart: add-vendored-remote
	$(call require-vendored)
	$(call check-incoming,helx-chart,$(HELX_CHART_BRANCH))
	@set -uo pipefail; \
	name="$(NAME)"; prefix="services/$$name/chart"; record="services/$$name/UPSTREAM_COMMIT"; \
	if test -z "$(FORCE)" && ! git diff --quiet -- "$$prefix" "$$record"; then \
		echo "REFUSING to replay into $$prefix -- it has uncommitted changes."; \
		echo "  A conflicted replay would be indistinguishable from your own edits."; \
		echo "  Commit or stash them, or rerun with FORCE=1."; \
		exit 1; \
	fi; \
	old=$$(sed -n 's/^upstream:[[:space:]]*//p' "$$record" | head -1); \
	up=$$(git rev-parse FETCH_HEAD); \
	n=$$(git rev-list --count "$$old..$$up" -- "charts/$$name"); \
	if test "$$n" = 0; then \
		echo "$$prefix already has every upstream change through $$(git rev-parse --short $$up); nothing to replay."; \
		exit 0; \
	fi; \
	echo "Replaying $$n upstream commit(s) on charts/$$name onto $$prefix:"; \
	git log --oneline "$$old..$$up" -- "charts/$$name" | sed 's/^/  /'; \
	git diff --src-prefix=a/ --dst-prefix=b/ "$$old" "$$up" -- "charts/$$name" \
		| git apply -3 -p3 --directory="$$prefix"; \
	status=$$?; \
	if test $$status -ne 0; then \
		tmp=$$(mktemp); \
		grep -v '^pending:' "$$record" \
			| awk -v c="$$up" '{print} /^upstream:/ && !d {print "pending:   " c; d=1}' > "$$tmp"; \
		mv "$$tmp" "$$record"; \
		echo; \
		echo "The replay left conflicts. $$record now carries a pending: line naming"; \
		echo "the commit being replayed, so you do not have to track it yourself."; \
		echo "Resolve the markers in $$prefix, then:"; \
		echo "    make update-vendored-chart-stamp NAME=$$name"; \
		exit 1; \
	fi; \
	$(MAKE) --no-print-directory update-vendored-chart-stamp NAME="$$name" COMMIT="$$up" RESOLVED=1; \
	echo "Replayed cleanly. A three-way apply stages what it applies, and it also"; \
	echo "skips hunks already present, so a clean run is not proof anything changed."; \
	echo "Review before committing:"; \
	echo "    git diff --cached -- $$prefix"

# pull-vendored: Replay upstream into every vendored chart in sequence.
# [VENDORED_CHARTS, HELX_CHART_URL, HELX_CHART_BRANCH, FORCE]
pull-vendored:
	@set -euo pipefail; \
	for name in $(VENDORED_CHARTS); do \
		$(MAKE) --no-print-directory pull-vendored-chart NAME="$$name"; \
	done

# Why this target does no git work. pull-vendored-chart runs a single
# `git apply -3`, and that one pass writes the cleanly merged hunks AND the
# conflict markers to disk -- it does not stop at the first clash and leave the
# rest pending. You then fix the markers by hand, which finishes the chart
# content. Nothing remains to re-apply. The only thing still stale is the
# record: `upstream:` names the commit from before the replay, so the chart
# keeps reporting as behind. Rewriting that line is this target's whole job.

# update-vendored-chart-stamp: Update services/<NAME>/UPSTREAM_COMMIT to say the
# chart now carries every upstream change through the replayed commit. Edits
# that file and nothing else. A conflicted pull leaves the commit in it as
# `pending:`, so the usual call needs no sha. Refuses while the chart still has
# unmerged index entries or conflict markers. COMMIT=<sha> overrides `pending:`,
# for stamping a commit by hand.
# [NAME, COMMIT]
update-vendored-chart-stamp:
	$(call require-vendored)
	@set -euo pipefail; \
	prefix="services/$(NAME)/chart"; record="services/$(NAME)/UPSTREAM_COMMIT"; \
	pending=$$(sed -n 's/^pending:[[:space:]]*//p' "$$record" | head -1); \
	want="$(COMMIT)"; \
	if test -z "$$want"; then want="$$pending"; fi; \
	if test -z "$$want"; then \
		echo "Nothing to stamp: $$record has no pending: line and no COMMIT was given."; \
		echo "  A conflicted 'make pull-vendored-chart NAME=$(NAME)' writes that line."; \
		echo "  To stamp an upstream commit by hand: make $@ NAME=$(NAME) COMMIT=<sha>"; \
		exit 1; \
	fi; \
	if test -z "$(RESOLVED)"; then \
		unmerged=$$(git diff --name-only --diff-filter=U -- "$$prefix"); \
		markers=$$(grep -rl '^<<<<<<< ' "$$prefix" 2>/dev/null || true); \
		if test -n "$$unmerged$$markers"; then \
			echo "REFUSING to stamp $$record -- the replay is not resolved yet:"; \
			for f in $$unmerged $$markers; do echo "    $$f"; done | sort -u; \
			echo "  Resolve them, then rerun."; \
			exit 1; \
		fi; \
	fi; \
	full=$$(git rev-parse "$$want^{commit}"); \
	today=$$(date -u +%Y-%m-%d); \
	tmp=$$(mktemp); \
	grep -v '^pending:' "$$record" \
		| sed -e "s/^upstream:.*/upstream:  $$full/" \
		      -e "s/^verified:.*/verified:  $$today/" > "$$tmp"; \
	mv "$$tmp" "$$record"; \
	echo "Stamped $$record -> $$full ($$today)"


# require-pyyaml: fail with an actionable message instead of a raw traceback.
define require-pyyaml
	@$(PYTHON) -c 'import yaml' >/dev/null 2>&1 || { \
		echo "$(PYTHON) cannot import PyYAML, which $(CI_SCRIPT) requires."; \
		echo "  Install it:            $(PYTHON) -m pip install -r .github/requirements-ci.txt"; \
		echo "  Or choose another:     make PYTHON=/path/to/python $@"; \
		exit 1; \
	}
endef

# require-service: the per-service targets need SERVICE=<name>.
define require-service
	@if test -z "$(SERVICE)"; then \
		echo "SERVICE is required, for example: make $@ SERVICE=user-mutator"; \
		echo "Available services:"; ls -1 services | sed 's/^/  /'; \
		exit 1; \
	fi; \
	if test ! -d "services/$(SERVICE)"; then \
		echo "services/$(SERVICE) does not exist. Available services:"; \
		ls -1 services | sed 's/^/  /'; \
		exit 1; \
	fi
endef

# The virtualenv is provisioned from the requirements file and re-provisioned
# only when that file changes, so depending on the stamp costs a stat.
$(VENV_STAMP): $(CI_REQUIREMENTS)
	@echo "Provisioning $(VENV) from $(CI_REQUIREMENTS)"
	@$(BOOTSTRAP_PYTHON) -m venv "$(VENV)"
	@"$(VENV_PYTHON)" -m pip install --quiet --upgrade pip
	@"$(VENV_PYTHON)" -m pip install --quiet --requirement "$(CI_REQUIREMENTS)"
	@touch "$@"

# check-services: 'all' is the whole list, so mixing it with service names means
# one of the two was not meant. Every target that reads SERVICES runs this,
# including the ones where SERVICES is optional.
define check-services
	@if test -n '$(filter all,$(SERVICES))' && test '$(words $(SERVICES))' -ne 1; then \
		echo 'SERVICES=all already covers every service; remove the other names.'; \
		exit 1; \
	fi
endef

# require-services: the local image targets act on an explicit list, so that a
# bare invocation cannot accidentally build every image in the repository.
# SERVICES=all is that list, spelled once, for when you did rebuild everything.
define require-services
	$(call check-services)
	@if test -z "$(SERVICES)"; then \
		echo 'SERVICES is required, for example: make $@ SERVICES="user-mutator ui"'; \
		echo 'Use SERVICES=all for every service listed below.'; \
		echo "Services that produce images:"; \
		$(PYTHON) $(CI_SCRIPT) image-plan | cut -f1 | sort -u | sed 's/^/  /'; \
		exit 1; \
	fi
endef

##@ ci Developer checks (see README.md "DevEx")
# ci-pip-install: Create the virtualenv and install the CI requirements into it.
# [VENV, BOOTSTRAP_PYTHON]
ci-pip-install: $(VENV_STAMP)
	@echo "Ready: $(VENV_PYTHON)"
	@echo "make targets and .github/scripts/*.sh use it automatically."
	@echo "To get it in your own shell (optional): source $(VENV)/bin/activate"

# ci-validate-everything: Validate every chart, lock, .helmignore, and image
# definition. [PYTHON, VENV]
ci-validate-everything: $(PYTHON_READY)
	@$(PYTHON) $(CI_SCRIPT) validate-config

# ci-check-versions: Require version bumps for anything whose artifact changed.
# [BASE, CHECK_VERSIONS_FLAGS, PYTHON, VENV]
ci-check-versions: $(PYTHON_READY)
	@git rev-parse --verify --quiet "$(BASE)^{commit}" >/dev/null || { \
		echo "BASE=$(BASE) does not resolve. Try BASE=origin/develop."; exit 1; }
	@# The release floor is read from origin/main and the v* tags on it.
	@# A stale copy sets the floor too low, so a local pass could fail in CI.
	@git fetch --quiet origin main 2>/dev/null || \
		echo "warning: could not fetch origin main; the release floor may be stale." >&2
	@$(PYTHON) $(CI_SCRIPT) check-versions --base "$(BASE)" $(CHECK_VERSIONS_FLAGS)

# ci-tests: Run the pre-push tests. [PYTHON, VENV]
ci-tests: $(PYTHON_READY)
	@$(PYTHON) -m unittest discover -s .github/scripts -p 'test_*.py'

# ci-tests-all: Run the post-push tests as CI does, including the pre-push tests.
# Requires Helm on PATH. [PYTHON, VENV]
ci-tests-all: ci-tests
	@command -v helm >/dev/null || { echo 'ci-tests-all requires Helm on PATH.' >&2; exit 1; }
	@$(PYTHON) -m unittest discover -s .github/scripts -p 'integration_*.py'

# pre-push: Run pre-push tests, validate metadata, check versions and locks, and check whitespace.
# [BASE, CHECK_VERSIONS_FLAGS, PYTHON, VENV]
pre-push: ci-tests ci-validate-everything ci-check-versions check-locks
	@git diff --check
	@echo "pre-push checks passed"

# install-hooks: Run pre-push automatically via git hooks. [HOOKS_PATH]
install-hooks:
	@git config core.hooksPath "$(HOOKS_PATH)"
	@echo "core.hooksPath = $(HOOKS_PATH)"
	@echo "Undo with: git config --unset core.hooksPath"

# pull-develop: Merge origin/develop into the current branch and commit the
# merge. A clean tracked worktree prevents this target from accidentally
# committing unfinished work. Untracked files are left alone. [PYTHON, VENV]
pull-develop:
	@if ! git diff --quiet || ! git diff --cached --quiet; then \
		echo "Refusing to pull: commit or stash tracked local changes first."; \
		exit 1; \
	fi
	$(call require-pyyaml)
	@pull_status=0; \
	git pull --no-rebase --no-commit origin develop || pull_status=$$?; \
	if ! git rev-parse -q --verify MERGE_HEAD >/dev/null; then \
		if test "$$pull_status" -ne 0; then \
			echo "Could not pull origin/develop; no merge is in progress."; \
			exit "$$pull_status"; \
		fi; \
		echo "origin/develop was fast-forwarded or already up to date; no merge commit is needed."; \
		exit 0; \
	fi; \
	non_lock_conflicts=(); \
	while IFS= read -r -d '' unmerged_path; do \
		case "$$unmerged_path" in \
			*/Chart.lock|Chart.lock) ;; \
			*) non_lock_conflicts+=("$$unmerged_path");; \
		esac; \
	done < <(git diff --name-only -z --diff-filter=U); \
	if test -n "$$non_lock_conflicts"; then \
		echo "There are merge conflicts outside generated Chart.lock files. Resolve them, then run make sync-locks before committing:"; \
		printf '%s\n' "$${non_lock_conflicts[@]}"; \
		exit 1; \
	fi; \
	if ! $(PYTHON) $(CI_SCRIPT) sync-lock --all; then exit 1; fi; \
	changed_locks=(); \
	while IFS= read -r -d '' changed_lock; do \
		changed_locks+=("$$changed_lock"); \
	done < <(git diff --name-only -z -- ':(glob)**/Chart.lock'); \
	if test -n "$$changed_locks"; then git add -- "$${changed_locks[@]}"; fi; \
	conflicts="$$(git diff --name-only --diff-filter=U)"; \
	if test -n "$$conflicts"; then \
		echo "There are still merge conflicts. Please resolve them before committing the merge:"; \
		printf '%s\n' "$$conflicts"; \
		exit 1; \
	fi; \
	GIT_EDITOR=true git commit --no-edit
##> Python setup is automatic; run make ci-pip-install to do it explicitly

# Recreate generated locks, then stage only locks that were unmerged before
# regeneration. Ordinary stale locks remain unstaged, as before.
define sync-lock-and-resolve
	@conflicted_locks=(); \
	while IFS= read -r -d '' lock; do \
		case "$$lock" in $(2)) conflicted_locks+=("$$lock");; esac; \
	done < <(git diff --name-only -z --diff-filter=U); \
	if ! $(PYTHON) $(CI_SCRIPT) sync-lock $(1); then exit 1; fi; \
	if test -n "$$conflicted_locks"; then \
		git add -- "$${conflicted_locks[@]}"; \
		echo "Resolved and staged conflicted Chart.lock file(s)"; \
	fi
endef

##@ locks Chart.lock maintenance
# sync-locks: Regenerate Chart.lock for every chart that declares dependencies.
# Charts without dependencies are skipped rather than treated as an error.
# [PYTHON, VENV]
sync-locks:
	$(call require-pyyaml)
	$(call sync-lock-and-resolve,--all,*/Chart.lock)

# sync-helx-lock: Regenerate only the umbrella chart's Chart.lock.
# [PYTHON, VENV]
sync-helx-lock:
	$(call require-pyyaml)
	$(call sync-lock-and-resolve,"$(UMBRELLA_CHART)",$(UMBRELLA_CHART)/Chart.lock)

# check-locks: Verify every lock matches its Chart.yaml without writing
# anything. [PYTHON, VENV]
check-locks:
	$(call require-pyyaml)
	@$(PYTHON) $(CI_SCRIPT) sync-lock --all --check

##@ build Building and inspecting one service
# build-chart SERVICE=<name>: Vendor dependencies, lint, and package one
# service chart. [PYTHON, VENV]
build-chart: $(PYTHON_READY)
	$(call require-service)
	@if test ! -f "services/$(SERVICE)/chart/Chart.yaml"; then \
		echo "services/$(SERVICE)/chart has no Chart.yaml"; exit 1; \
	fi
	@PYTHON="$(PYTHON)" bash $(BUILD_CHART) "services/$(SERVICE)/chart"

# locked-deps SERVICE=<name>: Print one chart's resolved dependency
# name/version/repository tuples. [PYTHON, VENV]
locked-deps: $(PYTHON_READY)
	$(call require-service)
	@$(PYTHON) $(CI_SCRIPT) locked-dependencies "services/$(SERVICE)/chart"

# candidate-version: Predict the -develop name from this checkout, without
# looking up the published chart or fetching origin/develop. [PYTHON, VENV]
candidate-version: $(PYTHON_READY)
	@$(PYTHON) $(CI_SCRIPT) candidate-version

# build-common-chart: Vendor dependencies, lint, and package the shared
# library chart. It lives outside services/, so build-chart cannot reach it.
# [PYTHON, VENV]
build-common-chart: $(PYTHON_READY)
	@PYTHON="$(PYTHON)" bash $(BUILD_CHART) "$(COMMON_CHART)"

# docker-build SERVICE=<name>: Build one service image exactly as CI builds it.
# [IMAGE_PLATFORM]
docker-build:
	$(call require-service)
	@if test ! -f "services/$(SERVICE)/Dockerfile"; then \
		echo "services/$(SERVICE) has no Dockerfile; it is chart-only"; exit 1; \
	fi
	@docker build --platform "$(IMAGE_PLATFORM)" -f "services/$(SERVICE)/Dockerfile" "services/$(SERVICE)"

##@ local-dev Choosing a chart
##> Package this checkout with chart defaults:
##>   make build-helx-chart
##> Pin just the ui image in a -local chart:
##>   make build-helx-chart SERVICES=ui TAG=test-login
##> Test chart edits with managed images from a successful develop run:
##>   make build-helx-chart SERVICES=all TAG=develop-<short hash>
##>   make helm-deploy-from-local
##> Install the last locally packaged archive:
##>   make helm-deploy-from-local
##> Install the develop candidate (version from origin/develop):
##>   make helm-deploy-from-ghcr
##> Install an exact published version without a branch lookup:
##>   make helm-deploy-from-ghcr CHART_VERSION=5.1.7

##@ local-dev Deploying a local build (see README.md "DevEx")
# build-helx-images SERVICES=<name...>: Build and tag one image per configured
# variant of each named service, using the same context and Dockerfile CI uses.
# [TAG, IMAGE_REGISTRY, IMAGE_PLATFORM, PYTHON, VENV]
build-helx-images: $(PYTHON_READY)
	$(call require-services)
	@set -euo pipefail; \
	plan=$$($(PYTHON) $(CI_SCRIPT) image-plan $(IMAGE_PLAN_FLAGS)); \
	while IFS=$$'\t' read -r component name reference context dockerfile; do \
		echo "Building $$reference:$(TAG) for $(IMAGE_PLATFORM)"; \
		docker build --platform "$(IMAGE_PLATFORM)" -f "$$dockerfile" -t "$$reference:$(TAG)" "$$context"; \
	done <<< "$$plan"
	@echo 'Next: make load-helx-images or make push-helx-images, with the same SERVICES and TAG$(if $(IMAGE_REGISTRY), and IMAGE_REGISTRY)'

# load-helx-images SERVICES=<name...>: Load the built images straight into a
# local cluster, so nothing has to reach a registry.
# [TAG, IMAGE_REGISTRY, CLUSTER_TOOL, CLUSTER_NAME, PYTHON, VENV]
load-helx-images: $(PYTHON_READY)
	$(call require-services)
	@set -euo pipefail; \
	tool="$(CLUSTER_TOOL)"; \
	if test "$$tool" = auto; then \
		for candidate in kind minikube k3d; do \
			if command -v "$$candidate" >/dev/null 2>&1; then tool="$$candidate"; break; fi; \
		done; \
	fi; \
	if test "$$tool" = auto; then \
		echo "No local cluster tool found. Install kind, minikube, or k3d,"; \
		echo "or use 'make push-helx-images' to push to a registry instead."; \
		exit 1; \
	fi; \
	plan=$$($(PYTHON) $(CI_SCRIPT) image-plan $(IMAGE_PLAN_FLAGS)); \
	while IFS=$$'\t' read -r component name reference context dockerfile; do \
		if ! docker image inspect "$$reference:$(TAG)" >/dev/null 2>&1; then \
			echo "$$reference:$(TAG) has not been built."; \
			echo 'Run: make build-helx-images SERVICES="$(SERVICES)" TAG=$(TAG)$(if $(IMAGE_REGISTRY), IMAGE_REGISTRY=$(IMAGE_REGISTRY))'; \
			exit 1; \
		fi; \
		echo "Loading $$reference:$(TAG) into $$tool"; \
		case "$$tool" in \
			kind) kind load docker-image "$$reference:$(TAG)" $${CLUSTER_NAME:+--name "$(CLUSTER_NAME)"} ;; \
			minikube) minikube image load "$$reference:$(TAG)" ;; \
			k3d) k3d image import "$$reference:$(TAG)" $${CLUSTER_NAME:+-c "$(CLUSTER_NAME)"} ;; \
			*) echo "Unsupported CLUSTER_TOOL: $$tool"; exit 1 ;; \
		esac; \
	done <<< "$$plan"

# push-helx-images SERVICES=<name...>: Push the built images to a registry,
# for a cluster that cannot be loaded into directly. Defaults to Harbor, so
# docker login
# containers.renci.org first, or set IMAGE_REGISTRY to push elsewhere.
# [TAG, IMAGE_REGISTRY, PYTHON, VENV]
push-helx-images: $(PYTHON_READY)
	$(call require-services)
	@set -euo pipefail; \
	plan=$$($(PYTHON) $(CI_SCRIPT) image-plan $(IMAGE_PLAN_FLAGS)); \
	while IFS=$$'\t' read -r component name reference context dockerfile; do \
		if ! docker image inspect "$$reference:$(TAG)" >/dev/null 2>&1; then \
			echo "$$reference:$(TAG) has not been built."; \
			echo 'Run: make build-helx-images SERVICES="$(SERVICES)" TAG=$(TAG)$(if $(IMAGE_REGISTRY), IMAGE_REGISTRY=$(IMAGE_REGISTRY))'; \
			exit 1; \
		fi; \
		echo "Pushing $$reference:$(TAG)"; \
		docker push "$$reference:$(TAG)"; \
	done <<< "$$plan"

# build-helx-chart: Package this checkout without building or publishing images.
# With no SERVICES, use the umbrella version and chart defaults. Otherwise
# package <umbrella version>-local and pin the selected components' images to
# TAG. SERVICES=all pins every image the umbrella depends on, the same set the
# develop candidate pins, so an image in images.yaml that the umbrella does not
# deploy is skipped rather than rejected.
# [SERVICES, TAG, IMAGE_REGISTRY, CHART_DIST, PYTHON, VENV]
build-helx-chart: $(PYTHON_READY)
	$(call check-services)
	@set -e; \
	args=("$(UMBRELLA_CHART)"); \
	services="$(strip $(RESOLVED_SERVICES))"; \
	if test -n "$(strip $(SERVICES))"; then \
		tag="$(if $(strip $(SERVICES)),$(TAG))"; \
		if test -z "$$tag"; then \
			echo 'TAG is empty: omit TAG for the local default, or specify the tag you built.'; exit 1; \
		fi; \
		if test -z "$$services"; then echo 'No image components resolved for SERVICES=all.'; exit 1; fi; \
		echo "Pinning $(if $(filter all,$(SERVICES)),every image the umbrella depends on,$$services) to $$tag$(if $(IMAGE_REGISTRY), at $(IMAGE_REGISTRY)); every other image keeps its chart defaults"; \
		args+=(--local-images "$$tag" "$(if $(filter all,$(SERVICES)),all,$$services)" $(if $(IMAGE_REGISTRY),"$(IMAGE_REGISTRY)")); \
	elif test -n "$(IMAGE_REGISTRY)"; then \
		echo 'IMAGE_REGISTRY only reaches the chart through an image pin, and'; \
		echo 'nothing is pinned here. Add SERVICES="a b" for the services you'; \
		echo 'pushed, or SERVICES=all if that was all of them.'; exit 1; \
	fi; \
	PYTHON="$(PYTHON)" CHART_PACKAGE_DIR="$(CHART_DIST)" bash $(BUILD_CHART) "$${args[@]}"; \
	git fetch --quiet origin main 2>/dev/null || \
		echo "warning: could not fetch origin main; what counts as released may be stale." >&2; \
	$(PYTHON) $(CI_SCRIPT) unreleased-images --pinned "$$services" || \
		echo "warning: could not check for unreleased images; the chart was still built." >&2
	@echo 'Next: make helm-deploy-from-local RELEASE=<name> NAMESPACE=<ns> VALUES="a.yaml b.yaml"'

# The helm-deploy-* targets differ only in where the chart comes from. Each
# define below is one piece of a single shell script that hands shell variables
# to the next -- values_args, values_shown, warnings, context, namespace, and
# chart_args -- so they are spliced into one recipe line, in the order the
# targets use them, and never run on their own.

# deploy-values-files: collect the files LOCAL_VALUES_FILE lists into
# values_args, warning about anything missing and counting it in warnings.
define deploy-values-files
	list="$(LOCAL_VALUES_FILE)"; \
	warnings=0; \
	values_shown=""; \
	values_args=(); \
	if test -f "$$list"; then \
		line_number=0; \
		entries=0; \
		while read -r entry || test -n "$$entry"; do \
			line_number=$$((line_number + 1)); \
			case "$$entry" in ''|'#'*) continue ;; esac; \
			entries=$$((entries + 1)); \
			case "$$entry" in \
				'~') entry="$$HOME" ;; \
				'~/'*) entry="$$HOME/$${entry#'~/'}" ;; \
			esac; \
			if test ! -f "$$entry"; then \
				echo "WARNING: $$list line $$line_number names $$entry, which does not exist."; \
				echo "         That file's values will not reach this release."; \
				warnings=$$((warnings + 1)); \
				continue; \
			fi; \
			values_args+=(--values "$$entry"); \
			values_shown="$$values_shown $$entry"; \
		done < "$$list"; \
		if test "$$entries" -eq 0; then \
			echo "WARNING: $$list names no values files."; \
			echo "         Add one values-file path per line, each relative to the"; \
			echo "         repository root; blank lines and # comments are ignored."; \
			warnings=$$((warnings + 1)); \
		fi; \
	else \
		echo "WARNING: no local values file at $$list."; \
		echo "         Create it there, with one values-file path per line,"; \
		echo "         each relative to the repository root, for example:"; \
		echo "           deploy/local-dev/my-cluster-values.yaml"; \
		echo "           deploy/local-dev/my-secret-values.yaml"; \
		echo "         It is gitignored, so it stays out of the repository."; \
		warnings=$$((warnings + 1)); \
	fi
endef

# deploy-namespace: the current kubectl context, and the namespace to deploy
# into -- NAMESPACE, or else the one that context selects.
define deploy-namespace
	context=$$(kubectl config current-context 2>/dev/null || echo '<none>'); \
	namespace="$(NAMESPACE)"; \
	if test -z "$$namespace"; then \
		namespace=$$(kubectl config view --minify --output jsonpath='{..namespace}' 2>/dev/null); \
		if test -z "$$namespace"; then \
			echo "No namespace to deploy into: NAMESPACE is unset and context"; \
			echo "$$context selects none. Deploying into 'default' is not assumed."; \
			echo 'Name one for this command:'; \
			echo '  make $@ NAMESPACE=<ns>'; \
			echo 'or set one on the context, for every command that follows:'; \
			echo '  kubectl config set-context --current --namespace=<ns>'; \
			exit 1; \
		fi; \
	fi
endef

# deploy-summary: the lines every deploy prints under its own heading.
define deploy-summary
	echo "  release   $(RELEASE)"; \
	echo "  context   $$context"; \
	echo "  namespace $$namespace"; \
	if test -n "$${values_shown}$(VALUES)"; then \
		values_first=yes; \
		for entry in $$values_shown $(VALUES); do \
			if test "$$values_first" = yes; then \
				echo "  values    $$entry"; \
				values_first=no; \
			else \
				echo "            $$entry"; \
			fi; \
		done; \
	else \
		echo "  values    (none)"; \
	fi
endef

# deploy-confirm: ask on the terminal before deploying -- every time when called
# with always, or with on-warnings only when something above warned.
# ASSUME_YES answers in advance; with no terminal to ask on, the deploy is
# cancelled rather than assumed.
define deploy-confirm
	if test "$(1)" = always || test "$$warnings" -gt 0; then \
		question='Proceed with the deploy?'; \
		if test "$$warnings" -gt 0; then \
			question='Proceed with the deploy anyway?'; \
		fi; \
		if test -n "$(ASSUME_YES)"; then \
			if test "$$warnings" -gt 0; then \
				echo "ASSUME_YES is set; continuing past $$warnings warning(s)."; \
			else \
				echo 'ASSUME_YES is set; continuing without asking.'; \
			fi; \
		elif (: < /dev/tty) 2>/dev/null; then \
			printf '%s [y/N] ' "$$question" > /dev/tty; \
			read -r reply < /dev/tty || reply=''; \
			case "$$reply" in \
				y|Y) ;; \
				*) echo 'Cancelled; nothing was deployed.'; exit 1 ;; \
			esac; \
		else \
			echo 'No terminal to ask on, so cancelling rather than assuming yes.'; \
			echo 'Set ASSUME_YES=1 to deploy without the prompt.'; \
			exit 1; \
		fi; \
	fi
endef

# deploy-helm-upgrade: install or upgrade RELEASE from chart_args -- the chart,
# plus anything that picks its version -- then every values file, then
# HELM_FLAGS.
define deploy-helm-upgrade
	helm upgrade --install "$(RELEASE)" "$${chart_args[@]}" \
		--namespace "$$namespace" \
		$${values_args[@]+"$${values_args[@]}"} \
		$(foreach values_file,$(VALUES),--values "$(values_file)") \
		$(HELM_FLAGS)
endef

# helm-deploy-from-local: Install or upgrade RELEASE from the archive
# build-helx-chart packaged, found through the pointer that build leaves
# behind. Values files come from LOCAL_VALUES_FILE, then VALUES. Asks first
# only when something looks wrong.
# [RELEASE, NAMESPACE, VALUES, LOCAL_VALUES_FILE, ASSUME_YES, HELM_FLAGS,
#  CHART_DIST]
helm-deploy-from-local:
	@set -euo pipefail; \
	pointer="$(UMBRELLA_PACKAGE_POINTER)"; \
	if test ! -f "$$pointer"; then \
		echo "No packaged umbrella chart at $$pointer."; \
		echo 'Run: make build-helx-chart'; \
		exit 1; \
	fi; \
	package=$$(cat "$$pointer"); \
	if test ! -f "$$package"; then \
		echo "$$pointer names $$package, which no longer exists."; \
		echo 'Run: make build-helx-chart to package it again.'; \
		exit 1; \
	fi; \
	$(call deploy-values-files); \
	$(call deploy-namespace); \
	echo "Deploying $$package"; \
	$(call deploy-summary); \
	$(call deploy-confirm,on-warnings); \
	chart_args=("$$package"); \
	$(call deploy-helm-upgrade)
##> Exporting TAG keeps all four agreeing; left unset it is recomputed from HEAD
##> each command. Unset SERVICES to leave every image on its chart defaults.

##@ local-dev Deploying a published candidate
# chart-registry-login: Log Helm in to the host of CHART_REGISTRY, ghcr.io by
# default, so helm-deploy-from-ghcr can pull from it. Helm asks for a username
# and password; for GHCR they are your GitHub username and a personal access
# token (classic) with the read:packages scope. [CHART_REGISTRY]
chart-registry-login:
	@echo 'Logging Helm in to $(CHART_REGISTRY_HOST), the host of $(CHART_REGISTRY).'
	$(if $(filter ghcr.io,$(CHART_REGISTRY_HOST)),@echo 'Username: your GitHub username. Password: a personal access token (classic) with read:packages.')
	@helm registry login "$(CHART_REGISTRY_HOST)"

# helm-deploy-from-ghcr: Install or upgrade RELEASE from the umbrella chart CI
# published to GHCR: the develop candidate inferred from origin/develop, unless
# CHART_VERSION names an exact published version. Run make chart-registry-login
# first. Values files come from LOCAL_VALUES_FILE, then VALUES. Always asks
# before deploying.
# [CHART_VERSION, CHART_REGISTRY, RELEASE, NAMESPACE, VALUES,
#  LOCAL_VALUES_FILE, ASSUME_YES, HELM_FLAGS, PYTHON, VENV]
helm-deploy-from-ghcr: $(PYTHON_READY)
	@set -euo pipefail; \
	chart="$(CHART_REGISTRY)/helx"; \
	$(call deploy-values-files); \
	version="$(CHART_VERSION)"; \
	version_source=""; \
	if test -z "$$version"; then \
		ref=origin/develop; \
		if ! git fetch --quiet origin develop 2>/dev/null; then \
			echo "WARNING: could not fetch origin develop, so $$ref may be"; \
			echo "         behind the candidate CI last published."; \
			warnings=$$((warnings + 1)); \
		fi; \
		scratch=$$(mktemp -d); \
		trap 'rm -rf "$$scratch"' EXIT; \
		if ! git show "$$ref:$(UMBRELLA_CHART)/Chart.yaml" > "$$scratch/Chart.yaml" 2>/dev/null; then \
			echo "Cannot read $(UMBRELLA_CHART)/Chart.yaml from $$ref, so the"; \
			echo "current develop candidate is unknown. Name a version instead:"; \
			echo '  make $@ CHART_VERSION=<version>'; \
			exit 1; \
		fi; \
		version=$$($(PYTHON) $(CI_SCRIPT) candidate-version --chart-dir "$$scratch"); \
		version_source=" (current develop candidate, from $$ref)"; \
	fi; \
	$(call deploy-namespace); \
	echo "Deploying $$chart"; \
	echo "  version   $$version$$version_source"; \
	$(call deploy-summary); \
	echo 'You must be logged in to $(CHART_REGISTRY_HOST) before continuing, since Helm pulls'; \
	echo 'the chart from there. If you are not, answer n, then run:'; \
	echo '  make chart-registry-login$(if $(filter-out file,$(origin CHART_REGISTRY)), CHART_REGISTRY=$(CHART_REGISTRY))'; \
	$(call deploy-confirm,always); \
	chart_args=("$$chart" --version "$$version"); \
	$(call deploy-helm-upgrade)
##> While the umbrella version stays the same, each successful develop run
##> replaces the candidate at that version. After a version bump, the expected
##> candidate may not be published yet.

##@ local-dev Tearing down a release
# uninstall-release RELEASE=<name>: Uninstall RELEASE, then delete the
# storage and credentials Helm leaves behind -- UNINSTALL_PVCS and
# UNINSTALL_SECRETS name them, and only the ones that exist are touched.
# Everything is listed for confirmation before anything is deleted. RELEASE has
# to be named explicitly: this deletes data, so the default is not assumed. A
# release that is already gone is not an error, which is what lets this finish a
# teardown that stopped halfway.
# [NAMESPACE, UNINSTALL_PVCS, UNINSTALL_SECRETS, ASSUME_YES]
uninstall-release:
	@set -euo pipefail; \
	if test '$(origin RELEASE)' = file; then \
		echo 'RELEASE is required, for example: make $@ RELEASE=$(RELEASE)'; \
		echo 'This deletes the release and its data, so no default is assumed.'; \
		exit 1; \
	fi; \
	context=$$(kubectl config current-context 2>/dev/null || echo '<none>'); \
	namespace="$(NAMESPACE)"; \
	if test -z "$$namespace"; then \
		namespace=$$(kubectl config view --minify --output jsonpath='{..namespace}' 2>/dev/null); \
		if test -z "$$namespace"; then \
			echo "No namespace to uninstall from: NAMESPACE is unset and context"; \
			echo "$$context selects none. Uninstalling from 'default' is not assumed."; \
			echo 'Name one for this command:'; \
			echo '  make uninstall-release RELEASE=$(RELEASE) NAMESPACE=<ns>'; \
			echo 'or set one on the context, for every command that follows:'; \
			echo '  kubectl config set-context --current --namespace=<ns>'; \
			exit 1; \
		fi; \
	fi; \
	release_present=yes; \
	if ! helm status "$(RELEASE)" --namespace "$$namespace" >/dev/null 2>&1; then \
		release_present=no; \
	fi; \
	pvcs=(); \
	pvcs_shown=""; \
	for name in $(UNINSTALL_PVCS); do \
		if kubectl get persistentvolumeclaim "$$name" --namespace "$$namespace" >/dev/null 2>&1; then \
			pvcs+=("$$name"); \
			pvcs_shown="$$pvcs_shown $$name"; \
		fi; \
	done; \
	secrets=(); \
	secrets_shown=""; \
	for name in $(UNINSTALL_SECRETS); do \
		if kubectl get secret "$$name" --namespace "$$namespace" >/dev/null 2>&1; then \
			secrets+=("$$name"); \
			secrets_shown="$$secrets_shown $$name"; \
		fi; \
	done; \
	release_shown='installed'; \
	if test "$$release_present" = no; then \
		release_shown='not installed'; \
		if test -n "$$pvcs_shown$$secrets_shown"; then \
			release_shown='not installed; deleting only what it left behind'; \
		fi; \
	fi; \
	echo "Uninstalling $(RELEASE)"; \
	echo "  context   $$context"; \
	echo "  namespace $$namespace"; \
	echo "  release   $$release_shown"; \
	echo "  pvcs     $${pvcs_shown:- (none present)}"; \
	echo "  secrets  $${secrets_shown:- (none present)}"; \
	if test "$$release_present" = no && test -z "$$pvcs_shown$$secrets_shown"; then \
		echo 'Nothing to uninstall or delete.'; \
		exit 0; \
	fi; \
	if test -n "$$pvcs_shown"; then \
		echo 'Deleting those claims destroys the data in them; this cannot be undone.'; \
	fi; \
	if test -n "$(ASSUME_YES)"; then \
		echo 'ASSUME_YES is set; continuing without asking.'; \
	elif (: < /dev/tty) 2>/dev/null; then \
		printf 'Proceed? [y/N] ' > /dev/tty; \
		read -r reply < /dev/tty || reply=''; \
		case "$$reply" in \
			y|Y) ;; \
			*) echo 'Cancelled; nothing was deleted.'; exit 1 ;; \
		esac; \
	else \
		echo 'No terminal to ask on, so cancelling rather than assuming yes.'; \
		echo 'Set ASSUME_YES=1 to uninstall without the prompt.'; \
		exit 1; \
	fi; \
	if test "$$release_present" = yes; then \
		helm uninstall "$(RELEASE)" --namespace "$$namespace"; \
	fi; \
	if test -n "$$pvcs_shown"; then \
		kubectl delete persistentvolumeclaim --namespace "$$namespace" \
			--ignore-not-found $${pvcs[@]+"$${pvcs[@]}"}; \
	fi; \
	if test -n "$$secrets_shown"; then \
		kubectl delete secret --namespace "$$namespace" \
			--ignore-not-found $${secrets[@]+"$${secrets[@]}"}; \
	fi
##> A claim can sit in Terminating until its pods are gone; kubectl waits it
##> out. Anything the charts did not create is left alone. PersistentVolumes
##> included: a Retain volume outlives its claim and is yours to delete.
