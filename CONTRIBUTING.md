# Contributing

roselabs maintains this tool for its own use. You are welcome to fork it and change your copy under the terms of the licence.

Pull requests are not accepted and are closed without review.

Bug reports are welcome as issues. They are read; a fix is not promised.

## Local checks

`just` and `uv` must be installed.

| Command | Runs |
|---|---|
| `just check` | the lock file check, a parse of the workflows and Ruff |
| `just test` | pytest over `apps/` and `packages/` |
| `just gate` | `check`, then `test`; CI runs it |
| `just audit` | OSV-Scanner 2.7.1 over the lock file; downloads the pinned release when it is not on the `PATH`; needs network access |
| `just fix` | Ruff's fixes |
