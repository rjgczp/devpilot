# DevPilot: start here

- Working directory: repository root. Check `git status --short --branch` and `git rev-parse HEAD`; do not overwrite in-progress work. Treat the current checkout, current PR/CI and applicable `openspec/` change as fresher than chat or historical phase tables.
- Read [development harness](docs/dev-harness.md) for the narrow MVP acceptance target, runnable commands, and PR handoff. Prefer the smallest change with a test that demonstrates the requested outcome.
- `make verify` runs the actual isolated browser demo. It is a bounded fixed fixture, never a production probe. Plain `go test ./...` is useful for backend changes but does not certify the browser/Worker path.
- Do not deploy, change production data, relax execution boundaries, enable public probing, or merge as part of local verification. Keep secrets and local credentials out of git, PR bodies and artifacts.
- Leave the next developer a branch/PR link, the verified head SHA, commands with real results, and one next step or blocker. Use the [PR checklist](.github/pull_request_template.md); do not require someone to copy an old chat to resume.
