# `gate` is what CI runs. `just <process> <recipe>` runs a recipe of `apps/<process>/justfile`.

mod filer 'apps/filer'
mod mcp 'apps/mcp'
mod alerts 'apps/alerts'

# Check that uv.lock matches the workspace, sync the locked dependencies, parse the workflows and lint the Python source with Ruff.
check:
    uv lock --check
    uv sync --frozen --all-packages
    uv run --no-project --with pyyaml==6.0.3 python -c 'import sys, yaml; [yaml.safe_load(open(p)) for p in sys.argv[1:]]; print("yaml: ok")' .github/workflows/*.yml
    uv run --frozen --all-packages ruff check .

# Sync the locked dependencies and run pytest over the processes and the package.
test:
    uv sync --frozen --all-packages
    uv run --frozen --all-packages pytest

# The deterministic gate CI runs: `check`, then `test`.
gate: check test

# Known-vulnerability scan of every tracked lock file (`uv.lock`) against the OSV database, with OSV-Scanner 2.7.1
# (outside the lock). It runs the `osv-scanner` on PATH when that is 2.7.1, else the release binary it downloads,
# checks against its SHA-256 and keeps in `.data/cache/tools/` of the clone, which every worktree of the clone shares.
# The lock files are named with `--lockfile`, so a checkout under a Git-ignored folder is
# scanned. Accepted advisories are `[[IgnoredVulns]]` entries of `osv-scanner.toml`. Needs the network, so it is not part of the gate;
# `.github/workflows/audit.yml` runs it.
audit:
    #!/usr/bin/env bash
    set -euo pipefail
    version=2.7.1
    if command -v osv-scanner >/dev/null && osv-scanner --version 2>/dev/null | grep -qx "osv-scanner version: $version"; then
        scanner=$(command -v osv-scanner)
    else
        case "$(uname -s)_$(uname -m)" in
            Darwin_arm64) target=darwin_arm64; sum=b22c02877a811c8f78956e8643efa554932b7378f590d13f8e97d4e9448a29f3 ;;
            Darwin_x86_64) target=darwin_amd64; sum=b8420d5485ba792626315f1bf9a5a2046e971d38eea75bf9090c38852dbc3b1b ;;
            Linux_aarch64|Linux_arm64) target=linux_arm64; sum=983d22fbad9724514e3fcc6acc83b5fa64c5ffa6b0d9f510028f22c1b223ff81 ;;
            Linux_x86_64) target=linux_amd64; sum=fb7dab19a8bd9bbe5c3189f09d4b7ee1820c9553a23bac202648a56efd2f6ee8 ;;
            *) echo "no osv-scanner $version build for $(uname -s) $(uname -m)" >&2; exit 1 ;;
        esac
        common=$(git rev-parse --path-format=absolute --git-common-dir)
        dir="$(dirname "$common")/.data/cache/tools/osv-scanner-$version"
        scanner="$dir/osv-scanner_$target"
        if [ ! -x "$scanner" ]; then
            mkdir -p "$dir"
            partial=$(mktemp "$dir/download.XXXXXX")
            trap 'rm -f "$partial"' EXIT
            curl -fsSL -o "$partial" "https://github.com/google/osv-scanner/releases/download/v$version/osv-scanner_$target"
            echo "$sum  $partial" | shasum -a 256 --check --status || { echo "osv-scanner_$target: SHA-256 mismatch" >&2; exit 1; }
            chmod +x "$partial"
            mv "$partial" "$scanner"
        fi
    fi
    lockfiles=()
    while IFS= read -r file; do lockfiles+=(--lockfile "$file"); done < <(git ls-files -- uv.lock '*/uv.lock' package-lock.json '*/package-lock.json' Cargo.lock '*/Cargo.lock' go.mod '*/go.mod')
    [ ${#lockfiles[@]} -gt 0 ] || { echo "no tracked lock file to scan" >&2; exit 1; }
    "$scanner" scan source --config osv-scanner.toml "${lockfiles[@]}"

# Switch to main and fast-forward it from origin; refuses local changes or a diverged main.
ff:
    #!/usr/bin/env sh
    set -eu
    if [ -n "$(git status --porcelain)" ]; then echo "ff: the working tree has changes" >&2; exit 1; fi
    git switch main
    git fetch origin main
    git merge --ff-only origin/main

# Apply Ruff's fixes to the Python source; rewrites source, so it is not part of the gate.
fix:
    uv sync --frozen --all-packages
    uv run --frozen --all-packages ruff check --fix .
