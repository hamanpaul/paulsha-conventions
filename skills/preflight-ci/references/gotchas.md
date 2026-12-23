# Preflight CI gotchas

## Missing repo-owned gates

- **Symptom:** skill-driven full preflight exits 2 before running gates.
- **Why:** the target repo does not declare `.project-policy.yml.preflight.steps`
  (or its deprecated legacy alias).
- **Fix:** declare typed validation/test commands. Use `--policy-only` only
  when policy-only execution is intentional.

## Repo-owned step failure reproducibility

- **Symptom:** preflight reports `<step>: FAIL ... (exit=N)` without the command's
  captured stdout/stderr.
- **Why:** repo-owned step output is intentionally not echoed; its executable
  contract remains the typed `argv`, `cwd`, and timeout in the project policy
  manifest. The engine-owned policy gate separately emits a bounded diagnostic.
- **Fix:** from the same checkout and environment, change to the declared `cwd`
  and rerun that step's exact `argv`. Do not reinterpret it through a shell or
  add PR metadata flags that are not part of the declared command.

## R-17 issue links

- **Symptom:** policy reports an R-17 warning.
- **Why:** PR body contains a bare `#N` without `Closes`, `Fixes`, or
  `Resolves`. This is advisory (WARN) and does not fail the gate; engines older
  than 1.0.20 still fail it.
- **Fix:** use a closing keyword if the PR should close the issue. A
  reference-only PR needs no change.

## "Not evaluated" is not a CI prediction

- **Symptom:** a bare `python3 -m policy_check --repo .` is green but the PR fails
  in CI.
- **Why:** without PR metadata the PR rules report `skip (not evaluated)`. They
  were not checked, so the result says nothing about them.
- **Fix:** run preflight with the real title, body, labels, base, and head. The
  `policy:` line lists any rule that was still not evaluated.

## R-09 changelog

- **Symptom:** policy reports R-09 failure.
- **Why:** code changed without a `changelog.d/*.md` fragment.
- **Fix:** add the fragment required by the target repo policy.

## R-22 after archive, rename, or removal

- **Symptom:** local preflight reports a newly dangling documentation
  reference.
- **Why:** canonical docs still reference the old path or symbol.
- **Fix:** update every reference before rerunning preflight.

## OpenSpec archive creates a placeholder purpose

- **Symptom:** canonical spec contains a `TBD` purpose after archive.
- **Why:** OpenSpec created a new main spec from a delta.
- **Fix:** replace the placeholder with the real capability purpose and run
  `openspec validate --all`.

## Source engine version skew

- **Symptom:** engine gate reports a VERSION mismatch.
- **Why:** the installed skill's adjacent `paulsha-conventions/VERSION` does
  not match the target repo's `.project-policy.yml.policy_version`. The wrapper
  does not pick another engine by itself.
- **Fix:** pass `--conventions-version <the pinned version>` to use an installed
  runtime of it, plus `--fetch-engine` if it is not installed. To move the
  repository to the newer version, follow the normal release/rollout process.

## `--conventions-version` is an unrecognized argument

- **Symptom:** the deployed launcher rejects the option although a new enough
  release is installed.
- **Why:** the launcher belongs to the active release. Installing an older bundle
  also activates it, and releases before 1.0.20 do not know these options.
- **Fix:** `policy-runtime-bundle activate --version <newest installed>`; the
  install command that preflight prints already ends with it. The active release
  does not affect which version a repository's pin selects.

## No installed runtime of a declared source

- **Symptom:** `no installed runtime of conventions source <repo>`.
- **Why:** the target refers to a distribution other than the running one. The
  running one is not used in its place, and a declaration alone never causes a
  download, because it would let a repository choose code this machine executes.
- **Fix:** install that distribution's bundle, or decide to trust it yourself:
  `--conventions-source https://<host>/<group>/<repo> --fetch-engine`.
- **If it is installed:** a runtime inside a git work tree is ignored on purpose,
  because a cloned repository could bring its own. Install it elsewhere, for
  example under `~/.local/share`.

## The target's conventions source is unclear or conflicting

- **Symptom:** `cannot tell which conventions source` or `more than one
  conventions source`, each with file and line.
- **Why:** an include path contains a CI variable that only GitLab can expand, or
  the manifest, workflows, and includes name different engines. Guessing could
  judge the repository with the wrong rules.
- **Fix:** pass the intended one with `--conventions-source` for this run, or make
  the declarations agree. A source the repository does not declare is refused.

## The fetched engine cannot reach its remote

- **Symptom:** `cannot reach <url> to resolve tag vX.Y.Z`, although the same host
  works in your shell.
- **Why:** the resolver runs git with a minimal environment and never prompts, so
  proxy or credential environment variables are not seen.
- **Fix:** configure the proxy or credential helper through `git config`. With no
  network, add `--offline` if that version was fetched before.

## A release tag moved

- **Symptom:** `tag vX.Y.Z of <url> moved`.
- **Why:** an earlier fetch bound that version to another commit. A release tag
  must not change, so neither commit is trusted.
- **Fix:** find out why the tag changed before removing the recorded
  `~/.cache/paulsha-conventions/preflight/@<host>/<repo>/vX.Y.Z.json`.

## Invalid cache artifact removal

- **Symptom:** `_populate_cache` reports `invalid cache artifact already exists`.
- **Why:** an interrupted resolve step created a partial cache at
  `~/.cache/paulsha-conventions/preflight/<repo-owner>/<repo>/<sha>`
  (`.../preflight/@<host>/<repo>/<sha>` for `--fetch-engine`).
- **Fix:** confirm the exact `<repo>@<sha>` target from the error and quarantine
  or trash only that directory (example:
  `~/.cache/paulsha-conventions/preflight/hamanpaul/paulsha-conventions/<sha>/`).
  Never delete parent directories like `~/.cache/paulsha-conventions/preflight/` or
  `~/.cache/paulsha-conventions/` wholesale.

## Remote CI disagrees with local preflight

- **Symptom:** local preflight passes but a remote provider fails.
- **Why:** provider setup, stale event metadata, billing, or a target config
  drift can still differ from local execution.
- **Fix:** compare the exact PR head/context and provider logs. Keep remote CI
  as final verification, not as the first filtering layer.
