# UI gallery publication

This guide owns gallery status, publication setup, permissions, and recovery. For design references, local rendering, and manual application checks, use the [UI development guide](UI_DEVELOPMENT.md#ui-review). The [contributing guide](../CONTRIBUTING.md#ci-and-required-checks) owns required CI checks.

## Status and freshness

The **UI gallery** workflow updates one `github-actions[bot]` comment per PR. When CI is requested or starts, it refreshes an existing gallery comment to show that new previews are being prepared, keeping the previous images available. The `in_progress` event also covers CI reruns, which do not emit `requested`. After CI completes, including failed runs that produced screenshots, the workflow publishes a GitHub Pages site with the 1280 × 720 resolution and refreshes the same comment. It shows the screens the PR changed, links to the full gallery and ZIP artifact, and the rendered commit and CI result. The status header shows the last update time in UTC, the latest PR commit, the latest matching CI run, and whether the images match that commit and CI attempt. The full gallery page uses the same grouped thumbnail layout as the local preview, with an Overview and navigation by application area. The [UI development guide](UI_DEVELOPMENT.md#rendered-ui-gallery) owns screenshot profiles and group selection. Images are synthetic previews without hardware validation.

### Changed screens

CI renders a pull request as the merge into its target branch, so the `tests` job records that target commit in the artifact as `base-commit.txt`. The comparison uses the `ui-gallery` artifact of a successful CI push run on the target branch at that commit. Screens changed by other merged PRs are then the same on both sides and are not shown as changes of this PR. Images are compared by decoded pixel data; compression and removed metadata do not count as a change. The comment lists changed, new and removed screens and shows up to 10 changed or new screens in a Before/After table. The PR's Pages gallery has a `changes.html` page with every pair, and only changed or removed baseline images are published under `before/`. A PR that changes no screen says so without images. When CI for the PR did not pass, screens it did not render are not reported as removed.

When no baseline is available, for example because the artifact has no recorded commit, the baseline artifact expired, the push run at that commit failed, or the PR targets `master`, whose pushes do not run CI, the comment says that changes cannot be shown and keeps up to six main screenshots in a collapsible section. Development push artifacts are kept for 90 days so older pull request runs still have a baseline.

### Failure and retry

A failed gallery build or Pages deployment updates the existing comment with a publication-failure status and a link to the gallery workflow, preserving previous previews. If no gallery comment exists, it creates a failure comment stating that no gallery has been published yet. A later successful publication replaces that status with the gallery in the same comment. A failed PR CI run is reported separately and can still have a gallery. Start notifications cannot overwrite a completed publication's status; events for an older PR commit or CI attempt cannot update the current comment. Start notifications do not create a comment before the first gallery or publication failure. Repeating the same status does not change its timestamp or create another comment.

### Artifacts and retention

The workflow rebuilds the site from available `ui-gallery` artifacts for all open PRs targeting `development` or `master`. Each artifact has a distinct URL, so reruns cannot show a cached image from an older artifact. If a new commit has not produced screenshots, an earlier commit still in that PR can remain visible with an explicit label. A rerun cannot reuse screenshots uploaded before its current attempt started. Closed PRs and expired artifacts are removed on the next publication. Run **UI gallery** manually from the default branch to refresh the site without a new CI run. A removed or expired gallery comment is updated when that PR is still open; the workflow does not create empty gallery comments.

## Activation and recovery

Publication uses the workflow and script on the repository's default branch. For setup or recovery, a repository administrator must select **Settings > Pages > Build and deployment > Source > GitHub Actions**. The `github-pages` environment must allow deployments from the default branch. If Pages is already configured for another site, review that use before selecting this gallery as the repository's Pages site. No PAT or extra secret is required. While publication is unavailable, review the `ui-gallery` ZIP artifact in PR CI.

The jobs `build-ui-gallery`, `publish-ui-gallery`, and `comment-ui-gallery` run in a separate workflow; the comment job also runs at CI start and after a failed build or deployment. They are not required PR checks and must not be added to the branch rulesets. A Pages or comment failure does not replace or bypass any software, packaging, or human review requirement. After setup or a failed deployment, run **UI gallery** manually from the default branch to publish the still-available artifacts and update PR comments without a new CI run.

Progress updates use a separate per-branch concurrency group so they cannot displace a queued Pages publication. Pages builds and deployments remain serialized across PRs.

## Permissions and trusted artifacts

PR CI keeps its read-only token. The gallery build checks out the trusted workflow revision, reads artifact data, and rebuilds its own HTML; it never checks out or executes PR code. ZIP path, file type, size, PNG header, and chunk checksum checks reject unsafe images, and PNG text metadata is removed. Only the deployment job can write Pages and request an OIDC token; only the comment job can write PR comments. Neither job can push repository contents. The local Actions check validates every YAML workflow under `.github/workflows/`. Screenshot grouping and page HTML come from the trusted shared gallery renderer, not artifact-supplied metadata. Older artifacts and unknown screenshot names remain viewable; unknown names appear under Other previews.
