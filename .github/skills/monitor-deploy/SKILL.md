---
name: monitor-deploy
description: Verify Git and Flux synchronization, reconcile stale Flux state, and monitor a Kubernetes deployment rollout.
---

# Deployment monitoring

Use this skill when asked to monitor deployment progress after a Git or Flux-managed change.

## Required workflow

1. Before committing or deploying, minimize the change:
   - Compare Helm values with the selected chart defaults.
   - Remove default or redundant chart values.
   - Preserve only intentional overrides and values required for the requested
     behavior.
   - Run the repository's HelmRelease validation and relevant render checks.
   - Review every persistent volume for a configured backup mechanism, such as
     VolSync. If a persistent volume lacks backup coverage, ask the user whether
     to implement a backup before continuing.
   - If PostgreSQL is enabled, review its backup configuration, including
     scheduled backups and object-storage credentials. If PostgreSQL lacks
     backup coverage, ask the user whether to implement it before continuing.

2. Show the complete pending Git state and pause for explicit confirmation:

   ```bash
   git status --short
   git diff --cached
   git diff
   ```

   Also identify any untracked files, since they are not included in either
   `git diff` command. Ask the user to confirm before staging, committing,
   pushing, reconciling, or deploying. Do not proceed on an implicit or
   ambiguous response; continue only after an explicit `Yes`.

3. Ensure the confirmed change is committed and pushed through the repository
   deployment workflow. Run:

   ```bash
   ./doit "<commit message>"
   ```

   Trust `doit` to render, encrypt, commit, and push the change. Do not use
   `git commit`, `git push`, or another direct commit/push workflow unless the
   user explicitly instructs you to do so. Direct Git read-only commands such
   as `git fetch` and `git rev-parse` remain allowed for verification.

   Fetch the current GitHub `main` branch and record its commit:

   ```bash
   git fetch origin main
   git rev-parse origin/main
   ```

   Do not claim deployment progress for uncommitted local changes.
4. Compare the GitHub `main` commit with Flux's source artifact and Kustomization revision:

   ```bash
   kubectl -n flux-system get gitrepository cluster \
     -o jsonpath='{.status.artifact.revision}{"\n"}'
   kubectl -n flux-system get kustomization <name> \
     -o jsonpath='{.status.lastAppliedRevision}{"\n"}'
   ```

5. If Flux is not synchronized to the current GitHub revision, explicitly reconcile the Git source and Kustomization:

   ```bash
   flux reconcile source git cluster
   flux reconcile kustomization <name> --with-source
   ```

   The `source git` subcommand does not accept `--with-source`; that flag
   belongs on the Kustomization reconciliation.

   Recheck both revisions before proceeding.
6. Monitor the HelmRelease until it observes the intended chart revision and becomes Ready:

   ```bash
   for i in $(seq 1 12); do
     ready=$(kubectl -n <namespace> get helmrelease <name> \
       -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')
     revision=$(kubectl -n <namespace> get helmrelease <name> \
       -o jsonpath='{.status.lastAttemptedRevision}')
     kubectl -n <namespace> get helmrelease <name> -o wide
     if [[ "$ready" == "True" && "$revision" == "<revision>" ]]; then
       break
     fi
     sleep 10
   done
   ```

   Stop the loop immediately when the HelmRelease is Ready at the intended
   revision; do not continue polling after success. If the loop expires without
   success, report that readiness was not confirmed.
   Refresh every 10 seconds during the initial rollout. If the status is progressing
   normally after two minutes, use 15-30 second refreshes; do not wait 120 seconds
   between checks unless the user explicitly requests it.

7. Monitor the workload rollout and readiness:

   ```bash
   kubectl -n <namespace> rollout status deployment/<deployment> --timeout=10m
   kubectl -n <namespace> get deployment,pods -o wide
   ```

   If using a bounded polling loop instead of `rollout status`, break immediately
   once the workload reaches the required ready/available state. Recheck workload
   status every 10-15 seconds while pods are starting, then widen the interval
   only after readiness has stabilized.

8. If progress stalls, inspect the HelmChart and recent events. Distinguish stale Git/Kustomization revisions, HelmChart artifact failures, Helm schema/render failures, Flux controller connectivity failures, and workload readiness failures. Do not claim the deployment succeeded until the HelmRelease is Ready and the workload is healthy.

## Reporting

Report the GitHub commit, Flux source and Kustomization revisions, reconciliation actions taken, HelmRelease status, and workload readiness. Never print secrets from Helm values, Kubernetes Secrets, or substituted configuration.
