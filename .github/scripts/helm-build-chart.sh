#!/usr/bin/env bash
set -euo pipefail

# Interpreter used for ci.py. Prefers the project virtualenv so this script
# works whether or not the venv is activated in your shell; override with
# PYTHON=... to use your own.
if [[ -z "${PYTHON:-}" ]]; then
  if [[ -x "${VENV:-.venv}/bin/python" ]]; then
    PYTHON="${VENV:-.venv}/bin/python"
  else
    PYTHON=python3
  fi
fi
readonly PYTHON

readonly COMMON_CHART="deploy/helm/helx-common/chart"
readonly UMBRELLA_CHART="deploy/helm/helx-chart"

# Set only by the caller's arguments, never by an exported channel or tag.
# Both image-pinned modes package dependency charts from the checkout by name.
# An empty services list pins every image the umbrella depends on; a named
# list must name only umbrella dependencies.
build_kind=plain
image_tag=''
services=''
image_registry=''

chart_field() {
  "$PYTHON" .github/scripts/ci.py chart-field "$1" "$2"
}

locked_dependencies() {
  "$PYTHON" .github/scripts/ci.py locked-dependencies "$1"
}

find_local_chart() {
  local name=$1
  local version=$2
  local chart_file candidate
  local -a chart_files=("$COMMON_CHART/Chart.yaml" services/*/chart/Chart.yaml)

  for chart_file in "${chart_files[@]}"; do
    [[ -f "$chart_file" ]] || continue
    candidate=${chart_file%/Chart.yaml}
    [[ "$(chart_field "$candidate" name)" == "$name" ]] || continue
    if [[ "$build_kind" != plain || "$(chart_field "$candidate" version)" == "$version" ]]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  return 0
}

resolve_file_dependency() {
  local chart_dir=$1
  local repository=$2
  local relative=${repository#file://}

  if [[ ! -d "$chart_dir/$relative" ]]; then
    echo "::error::Local dependency does not exist: $chart_dir/$relative" >&2
    return 1
  fi
  (cd "$chart_dir/$relative" && pwd)
}

pull_dependency() {
  local destination=$1
  local name=$2
  local version=$3
  local repository=$4
  local alias=$5

  case "$repository" in
    oci://*)
      helm pull "${repository%/}/$name" --version "$version" --destination "$destination"
      ;;
    http://*|https://*)
      helm repo add "$alias" "$repository" --force-update
      helm pull "$alias/$name" --version "$version" --destination "$destination"
      ;;
    *)
      echo "::error::Unsupported dependency repository for $name: $repository" >&2
      return 1
      ;;
  esac
}

prepare_dependencies() {
  local chart_dir=$1
  local rows name version repository source alias
  local repository_index=0

  # Always remove stale vendored archives, including when a chart no longer has dependencies.
  mkdir -p "$chart_dir/charts"
  find "$chart_dir/charts" -maxdepth 1 -type f -name '*.tgz' -delete

  # This command also verifies that Chart.lock exactly matches Chart.yaml.
  rows=$(locked_dependencies "$chart_dir")
  [[ -n "$rows" ]] || return 0

  while IFS=$'\t' read -r name version repository; do
    [[ -n "$name" ]] || continue
    source=""
    if [[ "$repository" == file://* ]]; then
      source=$(resolve_file_dependency "$chart_dir" "$repository")
    else
      source=$(find_local_chart "$name" "$version")
    fi

    if [[ -n "$source" ]]; then
      prepare_dependencies "$source"
      helm package "$source" --destination "$chart_dir/charts"
      continue
    fi

    repository_index=$((repository_index + 1))
    alias="ci-${repository_index}-$(printf '%s' "$name" | tr '/_' '--')"
    pull_dependency "$chart_dir/charts" "$name" "$version" "$repository" "$alias"
  done <<< "$rows"
}

apply_candidate_values() {
  local chart_dir=$1
  local values="$chart_dir/values.yaml"
  local backup_dir backup

  if [[ ! -f "$values" ]]; then
    echo "::error::Candidate chart has no values.yaml: $values" >&2
    return 1
  fi

  # helm package cannot take value overrides, so the working tree is edited and
  # restored on exit rather than leaving the candidate tags behind. The backup
  # must live outside the chart or helm package would ship it in the archive.
  backup_dir=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/helm-values.XXXXXX")
  backup="$backup_dir/values.yaml"
  cp "$values" "$backup"
  # shellcheck disable=SC2064
  trap "mv -f '$backup' '$values'; rmdir '$backup_dir' 2>/dev/null || true" EXIT

  local -a arguments=(--tag "$image_tag" --merge-into "$values")
  [[ -n "$services" ]] && arguments+=(--services "$services")
  [[ -n "$image_registry" ]] && arguments+=(--registry "$image_registry")

  "$PYTHON" .github/scripts/ci.py candidate-values "${arguments[@]}"
}

# Lint values come from .github/helm/lint-values/<chart name>.yaml; the
# umbrella's are composed from its dependencies' files, so ci.py writes them.
lint_chart() {
  local chart_dir=$1
  local values_file status=0

  values_file=$(mktemp "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/lint-values.XXXXXX")
  "$PYTHON" .github/scripts/ci.py lint-values "$chart_dir" --output "$values_file"
  helm lint "$chart_dir" --values "$values_file" || status=$?
  rm -f "$values_file"
  return "$status"
}

# Only the umbrella assembles every service chart, and only it has
# per-environment values files, so it is the one chart rendered here. The
# dependencies prepare_dependencies vendored are what it renders.
check_privilege_escalation() {
  local chart_dir=$1

  [[ "${chart_dir%/}" == "$UMBRELLA_CHART" ]] || return 0
  "$PYTHON" .github/scripts/ci.py check-privilege-escalation "$chart_dir"
}

package_chart() {
  local chart_dir=$1
  local chart_name=$2
  local chart_version=$3
  local package_dir package pointer

  # CHART_PACKAGE_DIR puts the archive somewhere the caller can predict, so a
  # later step -- make helm-deploy-from-local -- can deploy exactly what this
  # build produced. CI leaves it unset: it reads the path from $GITHUB_OUTPUT
  # and has no second invocation to hand it to.
  if [[ -n "${CHART_PACKAGE_DIR:-}" ]]; then
    package_dir="$CHART_PACKAGE_DIR"
    mkdir -p "$package_dir"
  else
    package_dir=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/helm-package.XXXXXX")
  fi
  if [[ "$build_kind" != plain ]]; then
    helm package "$chart_dir" --destination "$package_dir" --version "$chart_version"
  else
    helm package "$chart_dir" --destination "$package_dir"
  fi
  package="$package_dir/$chart_name-$chart_version.tgz"
  [[ -f "$package" ]] || {
    echo "::error::helm package did not create $package" >&2
    return 1
  }

  # Local deploy installs the last successful package, regardless of what is
  # currently checked out or which images the caller selected at build time.
  if [[ -n "${CHART_PACKAGE_DIR:-}" ]]; then
    pointer="$package_dir/.$(basename "${chart_dir%/}").path"
    printf '%s\n' "$package" > "$pointer"
  fi

  if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
    {
      printf 'chart-name=%s\n' "$chart_name"
      printf 'chart-version=%s\n' "$chart_version"
      printf 'package=%s\n' "$package"
    } >> "$GITHUB_OUTPUT"
  else
    printf '%s\n' "$package"
  fi
}

main() {
  local usage='usage: helm-build-chart.sh CHART_DIR [--local-images TAG "SERVICES"|all [REGISTRY] | --develop-images TAG]'
  local chart_dir=${1:?"$usage"}
  local chart_name chart_version
  shift
  if (( $# )); then
    case "$1" in
      --local-images)
        if (( $# < 3 || $# > 4 )) || [[ ! $3 =~ [^[:space:]] ]]; then
          echo "$usage" >&2; return 1
        fi
        build_kind=local
        # 'all' leaves services empty, so it pins exactly what --develop-images
        # pins. Expanding it to every image in images.yaml would also name
        # images the umbrella does not deploy, which candidate-values rejects.
        if [[ $3 != all ]]; then services=$3; fi
        image_registry=${4:-}
        ;;
      --develop-images)
        (( $# == 2 )) || { echo "$usage" >&2; return 1; }
        build_kind=develop
        ;;
      *) echo "$usage" >&2; return 1 ;;
    esac
    image_tag=${2:?An image-pinned build needs a literal image tag}
    if [[ "${chart_dir%/}" != "$UMBRELLA_CHART" ]]; then
      echo "::error::Image pins only apply to $UMBRELLA_CHART, not $chart_dir" >&2
      return 1
    fi
  fi

  [[ "$chart_dir" != *..* && -f "$chart_dir/Chart.yaml" ]] || {
    echo "::error::Invalid chart directory: $chart_dir" >&2
    exit 1
  }

  chart_name=$(chart_field "$chart_dir" name)
  chart_version=$(chart_field "$chart_dir" version)
  prepare_dependencies "$chart_dir"

  if [[ "$build_kind" != plain ]]; then
    chart_version=$("$PYTHON" .github/scripts/ci.py candidate-version \
      --kind "$build_kind" --chart-dir "$chart_dir")
    apply_candidate_values "$chart_dir"
  fi

  lint_chart "$chart_dir"
  check_privilege_escalation "$chart_dir"
  package_chart "$chart_dir" "$chart_name" "$chart_version"
}

main "$@"
