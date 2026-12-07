#!/usr/bin/env bash

set -Eeuo pipefail

usage() {
  echo "Usage: $0 <base-commit>"
}

if (($# != 1)); then
  usage
  exit 2
fi

base_commit=$1
repo_root=$(git rev-parse --show-toplevel)
age_key_file=${AGE_KEY_FILE:-"$repo_root/age.agekey"}
temporary_directory=$(mktemp -d "${TMPDIR:-/tmp}/doit-secrets.XXXXXX")
baseline_directory="$temporary_directory/baseline"
main_may_be_encrypted=false

cleanup() {
  status=$?
  trap - EXIT

  if [[ $status -ne 0 && $main_may_be_encrypted == true ]]; then
    if ! (cd "$repo_root" && clustertool decrypt >/dev/null 2>&1); then
      echo "Failed to restore decrypted secret files after an encryption error." >&2
    fi
  fi

  rm -rf "$temporary_directory"
  exit "$status"
}
trap cleanup EXIT INT TERM

if [[ ! -f $age_key_file ]]; then
  echo "age.agekey is required before secret manifests can be compared." >&2
  exit 1
fi

cd "$repo_root"
mkdir "$baseline_directory"

clustertool decrypt >/dev/null

secret_paths=()
while IFS= read -r -d '' path; do
  case "$path" in
  kubernetes/*.sops.yaml | \
    kubernetes/*.sops.yml | \
    kubernetes/*.secret.yaml | \
    kubernetes/*.secret.yml | \
    talos/secrets.sops.yaml | \
    talos/secrets.sops.yml)
      secret_paths+=("$path")
      ;;
  esac
done < <(git ls-files -z --cached --others --exclude-standard)

baseline_paths=()
for path in "${secret_paths[@]}"; do
  if git cat-file -e "$base_commit:$path" 2>/dev/null; then
    baseline_paths+=("$path")
  fi
done

git archive "$base_commit" \
  .sops.yaml \
  talos/clustertool.yaml \
  "${baseline_paths[@]}" |
  tar -x -C "$baseline_directory"
git -C "$baseline_directory" init -q
install -m 600 "$age_key_file" "$baseline_directory/age.agekey"

(
  cd "$baseline_directory"
  clustertool decrypt >/dev/null
)

unchanged_paths=()
deleted_paths=()
for path in "${secret_paths[@]}"; do
  if [[ ! -e $path ]]; then
    deleted_paths+=("$path")
    continue
  fi

  if [[ -f $baseline_directory/$path ]] && cmp -s "$path" "$baseline_directory/$path"; then
    unchanged_paths+=("$path")
  fi
done

main_may_be_encrypted=true
clustertool encrypt

for path in "${unchanged_paths[@]}"; do
  restored_blob="$temporary_directory/restored-${path//\//_}"
  git cat-file blob "$base_commit:$path" >"$restored_blob"
  cat "$restored_blob" >"$path"
done

changed_count=$((${#secret_paths[@]} - ${#unchanged_paths[@]} - ${#deleted_paths[@]}))
printf 'Reused ciphertext for %d unchanged secret manifests; encrypted %d changed manifests; retained %d deletions.\n' \
  "${#unchanged_paths[@]}" \
  "$changed_count" \
  "${#deleted_paths[@]}"
