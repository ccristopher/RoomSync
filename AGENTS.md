# RoomSync

Read `AGENTS.local.md` when present for checkout-specific instructions. Keep shared agent rules in this file and private workspace details in the ignored local file.

## Motion

Always use the project’s `$apple-design` skill before adding or changing any visible motion anywhere in RoomSync. Read `.agents/skills/apple-design/SKILL.md` and follow its reference instructions, including `references/hig/motion.md`.

This includes transitions, hover and press feedback, layout shifts, expanding panels, scrolling, visualizers, and music-reactive movement, even when motion is incidental to another change. Verify the affected interaction with normal and reduced motion.

## Git and GitHub

- Edit and test in the current worktree by default. Get authorization before creating a branch, committing, pushing, opening or merging a pull request, tagging, releasing, or deploying. A single request can authorize multiple steps. Before changing Git state, inspect the current branch, worktree, and staged changes. Preserve unrelated work and existing staging.
- Reuse the branch assigned to the task. When authorized to create a branch, start from the intended base and name it `type/short-kebab-case-description`, such as `fix/playback-reconnect`. Use `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, or `test` as the type. Reserve `rc/*` and `release/*` for authorized release work. Keep scratch branches local.
- Make one commit per coherent change. Stage only the intended paths or hunks, review the full staged diff, run `git diff --cached --check`, and run the relevant project checks. If the index contains unrelated changes, isolate the task before committing and preserve the existing staging. Exclude credentials, personal hardware details, private media, local configuration, logs, captures, and generated artifacts from Git.
- Use `type(scope): imperative summary` for commit subjects and PR titles, for example `fix(playback): reconnect after Cider restarts`. Use the branch types above, with `release` also allowed for release work. Write a short lowercase scope, describe what changed, and put rationale or extra detail in the commit body. In the PR, summarize the change and report checks actually run and their results.
- Verify the remote URL, target branch, and full outgoing commit range before a push. The private repository is `ccristopher/RoomSync-Private` and the public repository is `ccristopher/RoomSync`. In the shared checkout they are usually `origin` and `public`, respectively. Review the outgoing history for private commits and files before publishing to the public repository. Start public changes from the public base.
- Land changes to `main` through a focused PR with passing required checks. Squash by default and use the approved PR title for the squash commit. Delete a task branch only after confirming the merge and when cleanup is authorized. Get specific approval before force-pushing, rewriting shared history, or deleting tags.

## Releases and deployments

- Use `vMAJOR.MINOR.PATCH` for release tags. Verify the exact commit, version, release notes, and expected artifacts before tagging or publishing. Use the release build workflow and verify its outputs when the release includes a Windows installer. Keep generated installers and wheels in release assets.
- Treat building a Windows installer, publishing a GitHub release, and deploying the public demo as separate actions. Use the instructions for the intended demo checkout, keep private tracks and lighting assets out of Git, and verify the live URL after an authorized deployment.
