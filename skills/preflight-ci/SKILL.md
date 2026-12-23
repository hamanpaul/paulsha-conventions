---
name: preflight-ci
description: >-
  Run a repository's policy, OpenSpec, and test gates locally before push, PR,
  or merge. This skill is owned and deployed by paulsha-conventions and uses
  its canonical policy-preflight engine instead of relying on GitHub Actions
  as the first filtering layer.
---

# Preflight CI

## Authority

This skill and `policy_check.preflight` are both owned by
`hamanpaul/paulsha-conventions`.

- The skill owns agent-facing routing and the local execution entrypoint.
- `policy-preflight` owns PR context, engine identity, gate orchestration, and
  the final verdict.
- The target repository owns validation/test commands through
  `.project-policy.yml.preflight.steps` (the deprecated `.paul-project.yml`
  alias remains accepted during the compatibility window).
- GitHub or GitLab CI remains a remote merge gate, but it is not the primary
  place where avoidable policy/test failures are discovered.

Do not copy resolver or gate logic into this skill. In developer source mode
the wrapper delegates to the adjacent canonical checkout. In deployed mode it
delegates to the stable runtime launcher, which selects the exact installed
release requested by the target manifest and never falls back to `current`.
Both accept the same options below, and both judge the repository they run in:
`--repo`, `--engine-source`, and `--installed-manifest` are rejected. Both print one
`selection:` line with the source, exact version, artifact, and the reason for each
choice, and engines from 1.0.20 on also one `revision:` line with the commit that is
checked. Read them before trusting a verdict.

## Workflow

1. Finish and commit code, changelog, and documentation changes. Uncommitted ones are
   in the files that rules read but not in the PR diff; if the `revision:` line
   reports any, commit and rerun before you trust a `PREFLIGHT PASS`.
2. Draft the exact PR title, body, labels, base, and head.
3. Confirm the target repo declares its gates:

   ```yaml
   preflight:
     steps:
       - name: openspec
         kind: validation
         argv: ["openspec", "validate", "--all"]
         when_path_exists: "openspec"
       - name: tests
         kind: tests
         argv: ["python3", "-m", "pytest", "-q"]
   ```

4. Before the PR exists, run:

   ```bash
   ~/.agents/skills/preflight-ci/scripts/preflight.sh \
     --pr-title "<title>" \
     --pr-body-file <body.md> \
     --pr-labels "<a,b>" \
     --base main
   ```

5. For an existing PR of this repository, with its head commit checked out, run:

   ```bash
   ~/.agents/skills/preflight-ci/scripts/preflight.sh --pr <N>
   ```

6. Push or merge only after `PREFLIGHT PASS`. Verify remote checks and review
   threads afterward; do not use a green remote run to excuse a failed local
   preflight.

## Choosing the engine

Without options the target repository decides, and a missing or mismatched
engine is a failure, never a substitute.

- **Version**: `--conventions-version X.Y.Z`, else the manifest's
  `policy_version`, else an error. An explicit version that differs from the pin
  applies to this run only, changes nothing on disk, and ends with
  `PREFLIGHT PASS (override: X; repo pins Y)`. That is not the pinned gate: do
  not report it as one.
- **Source**: detected from the target's `conventions_engine.repo`, its
  `reusable-policy-check.yml` workflow reference, or a GitLab `include` of
  `paulsha-conventions`, `arc-conventions`, or an installed distribution. No
  reference means the running distribution. A source installed as another
  distribution is run through that distribution's own launcher. References that
  conflict or contain a CI variable are an error; settle it with
  `--conventions-source` (installed distribution name, `owner/repo`, or https
  URL), which must be one of the declared sources.
- **Not installed**: run the install command the error prints, or add
  `--fetch-engine` to allow a verified checkout of the exact release tag. Nothing is fetched because a
  target repository merely declares a source; name it with `--conventions-source`,
  as a full https URL unless that distribution is installed.
- **Offline**: `--fetch-engine --offline` uses only what an earlier
  `--fetch-engine` run cached and otherwise fails.

```bash
PREFLIGHT=~/.agents/skills/preflight-ci/scripts/preflight.sh

# another version for this run only
"$PREFLIGHT" --conventions-version X.Y.Z --pr-title "<title>" --pr-body-file <body.md>

# a repository that has not adopted conventions: built-in minimal config, policy only
"$PREFLIGHT" --conventions-version X.Y.Z --policy-only --pr-title "<title>" --pr-body-file <body.md>

# the same, with rules and steps from a manifest kept outside the repository
"$PREFLIGHT" --conventions-version X.Y.Z --project-config <manifest.yml> \
  --pr-title "<title>" --pr-body-file <body.md>
```

The external manifest needs the same required keys as `.project-policy.yml`; steps
are optional with `--policy-only`:

```yaml
policy_profile: flat
policy_version: X.Y.Z
preflight:
  steps:
    - {name: tests, kind: tests, argv: ["python3", "-m", "pytest", "-q"]}
```

In a repository without a manifest, R-08, R-13, and R-14 are reported as not
evaluated; every other rule is judged as usual and may fail. Selecting a version
other than the pin, or checking such a repository, needs an engine of 1.0.20 or
newer.

## Modes

- `--offline`: no network-capable engine resolver operation; manual PR
  metadata is required. The skill-owned source engine is already local.
- `--policy-only`: explicitly run only policy. This is also the only allowed
  skill mode when neither the target repo nor a `--project-config` declares
  `preflight.steps`.
- `--skip-tests`: skip only steps declared with `kind: tests`.
- `PSC_PREFLIGHT_PYTHON`: optional Python interpreter used to start the
  canonical engine. Project test interpreters belong in each step's `argv`.
- `PSC_CONVENTIONS_ROOT`: optional deployed runtime root fallback. A
  bundle-managed skill first derives its custom runtime root from its resolved
  physical location, then falls back to this variable, `XDG_DATA_HOME`, and
  the default HOME location.

## Failure handling

Read [references/gotchas.md](references/gotchas.md) before diagnosing a
repeated policy/OpenSpec failure. Never print PR metadata, matched secrets, or
tokens in troubleshooting output.
