# Contributing

You need Python 3.10+ and Git. Claude Code is not required: the tests and the demo use
synthetic data.

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"      # Windows: .venv\Scripts\python
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
.venv/bin/python -m mypy                         # strict, configured in pyproject.toml
.venv/bin/python -m pytest
.venv/bin/python scripts/record_demo.py --check  # after changing the renderer or the demo
```

- Use invented fixtures only. Never commit real prompts, transcripts, paths or session files.
- Keep the readers defensive. Claude Code's local formats are undocumented, so tolerate
  missing fields, unknown record types and malformed lines.
- Keep code typed, and keep modules small and documented.
- `agentview spawn`, `land` and `close` are tested against real temporary Git repositories and a fake
  `claude` (`tests/fakeclaude.py`) shaped like Claude Code's real output. If Claude Code's
  background-agent output changes, update the fake from a real run in a throwaway, trusted
  repository, never from a real transcript or `claude agents` listing.
- `tests/fakegh.py` stands in for GitHub; no test may ask the real one. `tests/test_land.py` runs the Git
  commands of `GITMANAGER.md` as written there, so change both together.
- The control path must stay unforced: no process signals, `--force`, `-D`, `reset`, `clean`
  or Claude Code discard flags (`tests/test_close.py` checks this). The one exception is a Codex launch
  that did not start properly, which the call that started it ends with SIGTERM.
- Tests sit in the file of the module they are about; what they share is in `tests/conftest.py`.
- If the README animation should change, regenerate it with `python scripts/record_demo.py`.
- Note user-visible changes in `CHANGELOG.md`.

## Releasing

1. On a branch, update the version in `pyproject.toml`, move `CHANGELOG.md`'s Unreleased notes under
   it, with the release date, and make `README.md` install `@vX.Y.Z` and no longer call that the
   development version.
2. If the renderer or the demo changed, run `python scripts/record_demo.py` and commit the SVGs.
3. Open a pull request, as for any other change: `main` is protected, and takes it once its checks
   are green.
4. When CI has also passed on the merge commit on `main`, tag that commit `vX.Y.Z` and push the tag.
   Then give `main` the next `.dev0` version.
5. Install the tag from a clean environment
   (`pipx install git+https://github.com/BDSchenck/agentview.git@vX.Y.Z`) and run `agentview --demo`
   and `agentview --demo --with-manager`.
6. Publish a GitHub release with the changelog section, then check the published README: the CI
   badge, the animation and its still frame.
