#!/usr/bin/env bash
set -euo pipefail
benchmark_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$benchmark_dir/../.." && pwd)"
source "$repo_dir/scripts/env.sh"
cd "$benchmark_dir"
exec fnox exec --config "$repo_dir/fnox.toml" -- uv run --locked python -m omw "$@"
