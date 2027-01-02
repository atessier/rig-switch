
## Versions and installs (rig-switch)

- Every change goes under a `## vX.Y.Z (unreleased)` heading at the top of `CHANGELOG.md`, in the same commit. Fixes bump the patch (1.0.1 -> 1.0.2), new features or changed behaviour bump the minor (1.0.1 -> 1.1.0). Several changes can share one version.
- Before picking the number, read CHANGELOG.md and `git tag`: never reuse or move a version or a tag.
- Nothing here deploys by itself: the human installs it on the rig (sudo). Never install, restart a service or run sudo in any form. When a version is ready, say so and give the install command for the human.
- After the human installs, the version is tagged on master: `git tag -a vX.Y.Z -m "Install vX.Y.Z"` and `git push origin refs/tags/vX.Y.Z` (remote = the -private repo).
- A public release (release.sh) only uses an existing tag; "(unreleased)" is removed in a new commit before it, never by retagging.
- In every report, give the version and the commits, so the human can update the release tracker.
