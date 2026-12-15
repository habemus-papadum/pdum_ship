# Coordinated Python releases

A uv workspace can publish a dependency and its consumers together. Give Ship
the exact set of packages. It computes a version for each from its own tags,
orders dependency uploads first, and raises the floors between the selected
packages. Other packages retain their versions and dependency requirements.

## Preview

Suppose `demo-models` last released 1.4.3 and `demo-client` last released 0.7.1.
The client depends on `demo-models>=1.4` and needs a new API in that package.
Preview the change from a checkout with current tags.

```sh
uv run --locked ship release demo-client demo-models --bump minor --dry-run
```

The plan lists `demo-models 1.5.0` first and `demo-client 0.8.0` second. The
client will require `demo-models>=1.5.0`. A dry run leaves the manifests,
lockfile and tags alone. Inspect the proposed floors. Every direct dependency
among the selected packages takes the new minimum, including optional extras.
Release unrelated changes separately when an older floor should stay valid.

## Run through GitHub Actions

The existing `package` input accepts a comma-separated list of Python names.
Use a revision of the shared action and a locked installation of Ship that
both support coordinated releases. A caller that validates package names or
checks fresh installs must do so for **each** requested name.

```sh
gh workflow run release.yml -f package=demo-client,demo-models -f bump=minor -f dry_run=true
```

After the designated operator authorizes publication, repeat with
`dry_run=false`. When the repository explicitly allows preflight and
publication in a single authorized job, pass `plan_first=true` alongside
`dry_run=false` instead. The caller must expose and forward the option.
It defaults to false. A dry run always stops before publication.

`plan_first` invokes `--plan-first`. Ship prints a dry plan, rechecks the remote
branch, tags, registry and source commit, and stops if the plan changes. This
option also works for one package. The shared action requires a successful
CI result for either a coordinated or plan-first release. Both modes require
release tests, registry checks and an atomic push for publication.

## Constraints

- Select at least two distinct publishable Python projects from one locked uv
  workspace. Use one bump level for all selected packages. A manually supplied
  version, mixed ecosystems, coupled repositories, tag-only projects and
  `publish = false` targets are unsupported for a coordinated release.
- Declare dependencies statically with one `>=` floor on every selected
  dependency. Use uv workspace sources. Ship preserves extras and markers,
  considers all optional dependencies when determining order and refuses cycles.
  Unselected dependencies must already be available to consumers.
- Only selected workspace versions may move in `uv.lock`. A dependency
  resolution change needs a separate, tested update.
- The selected distributions must each produce a single wheel. Ship verifies
  its name, version and internal dependency floors before the first upload.

## What happens on failure

All packages are prepared and built before publication. Ship runs each
distinct configured release test command once against the proposed workspace.
Build, validation or test failures restore the original versions, floors and
lockfile. Ship also rechecks the remote branch before starting the uploads.

For each package, Ship uploads the built files once and reads back the
registry's Simple API until it sees each filename. It checks SHA-256 digests
where advertised. A failed or inconclusive verification stops the next upload.
Only the metadata read is retried.

Registry uploads are independent. Earlier uploads may already be visible if
a later step fails. Preserve the interrupted-release artifact. Its receipt
records the source commit, completed uploads, any uncertain package and the
files for **all** selected packages. A failure in `registry verification`
means that the upload command succeeded but the registry contents could not
be confirmed. Inspect the actual files before any recovery attempt. Follow the
[interrupted release procedure](../README.md#interrupted-releases) to complete
only missing work.

Once all uploads are confirmed, Ship pushes one release commit and all the
individual tags atomically. It restores each development marker in a separate
commit, retaining the new dependency floors.
