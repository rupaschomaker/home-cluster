#!/usr/bin/env bash

set -euo pipefail

repository=""
confirm=false
include_tags=("type/minor" "type/patch")
exclude_tags=("no-automerge")
custom_tags=false
custom_exclude_tags=false

usage() {
	cat <<'EOF'
Usage: merge-open-prs.sh [--repo OWNER/REPO] [--tag LABEL ...] [--exclude-tag LABEL ...] [--yes]

List open pull requests authored by renovate[bot] with any included label and no excluded labels.
By default, include type/minor or type/patch and exclude no-automerge.
Pass --yes to squash-merge every listed pull request and delete its branch; without it, the script is a dry run.

Options:
  --repo OWNER/REPO  Select a repository (default: current repository).
  --tag LABEL        Include pull requests with this label; repeat to include multiple labels.
                     Specifying --tag replaces the default included labels and clears the
                     default excluded label unless --exclude-tag is also specified.
  --exclude-tag LABEL
                     Exclude pull requests with this label; repeat to exclude multiple labels.
  --yes              Squash-merge all listed pull requests and delete their branches.
  -h, --help         Show this help.
EOF
}

while (($#)); do
	case "$1" in
	--repo)
		if (($# < 2)); then
			echo "error: --repo requires OWNER/REPO" >&2
			exit 2
		fi
		repository=$2
		shift 2
		;;
	--tag)
		if (($# < 2)) || [[ -z "$2" ]]; then
			echo "error: --tag requires a non-empty label" >&2
			exit 2
		fi
		if [[ "$custom_tags" != true ]]; then
			include_tags=()
			custom_tags=true
			if [[ "$custom_exclude_tags" != true ]]; then
				exclude_tags=()
			fi
		fi
		include_tags+=("$2")
		shift 2
		;;
	--exclude-tag)
		if (($# < 2)) || [[ -z "$2" ]]; then
			echo "error: --exclude-tag requires a non-empty label" >&2
			exit 2
		fi
		custom_exclude_tags=true
		exclude_tags+=("$2")
		shift 2
		;;
	--yes)
		confirm=true
		shift
		;;
	-h | --help)
		usage
		exit 0
		;;
	*)
		echo "error: unknown option: $1" >&2
		usage >&2
		exit 2
		;;
	esac
done

for command in gh jq; do
	if ! command -v "$command" >/dev/null 2>&1; then
		echo "error: $command is required" >&2
		exit 1
	fi
done

if [[ -z "$repository" ]]; then
	repository=$(gh repo view --json nameWithOwner --jq .nameWithOwner)
fi

included_tags=$(jq -n '$ARGS.positional' --args "${include_tags[@]}")
excluded_tags=$(jq -n '$ARGS.positional' --args "${exclude_tags[@]}")
pull_requests=$(gh api --paginate \
	"repos/$repository/pulls?state=open&per_page=100" \
	--jq '.[] | select(.user.login == "renovate[bot]") | {number, title, url: .html_url, labels: [.labels[].name]}' |
	jq -s --argjson included_tags "$included_tags" --argjson excluded_tags "$excluded_tags" \
		'map(select(any(.labels[]; . as $label | $included_tags | index($label)) and all(.labels[]; . as $label | $excluded_tags | index($label) == null)))')
count=$(jq 'length' <<<"$pull_requests")

if ((count == 0)); then
	printf 'No open pull requests by renovate[bot] in %s with included labels %s and excluded labels %s.\n' \
		"$repository" "$(IFS=', '; echo "${include_tags[*]}")" "$(IFS=', '; echo "${exclude_tags[*]}")"
	exit 0
fi

printf 'Open pull requests by renovate[bot] in %s with included labels %s and excluded labels %s (%d):\n' \
	"$repository" "$(IFS=', '; echo "${include_tags[*]}")" "$(IFS=', '; echo "${exclude_tags[*]}")" "$count"
jq -r '.[] | "#\(.number) \(.title) — \(.url)"' <<<"$pull_requests"

if [[ "$confirm" != true ]]; then
	echo "Dry run only; pass --yes to squash-merge and delete branches for these pull requests."
	exit 0
fi

merge_failures=0
while IFS= read -r number; do
	if ! gh pr merge "$number" --repo "$repository" --delete-branch --squash; then
		echo "error: failed to merge PR #$number; continuing." >&2
		merge_failures=$((merge_failures + 1))
	fi
done < <(jq -r '.[].number' <<<"$pull_requests")

if ((merge_failures > 0)); then
	echo "Failed to merge $merge_failures pull request(s)." >&2
	exit 1
fi
