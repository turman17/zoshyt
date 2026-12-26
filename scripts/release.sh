#!/usr/bin/env bash
# Builds the files of a release into dist/ and prints the Homebrew formula for them.
# The version is the one in pyproject.toml. It publishes nothing.
set -euo pipefail
cd "$(dirname "$0")/.."

version=$(uv version --short)
trap 'rm -f requirements.lock' EXIT
rm -rf dist
# The exact versions and hashes the tests ran with, for every platform.
uv export --quiet --locked --no-dev --no-emit-project --format requirements.txt -o requirements.lock
uv build --quiet

sdist=dist/zoshyt-$version.tar.gz
sha=$(shasum -a 256 "$sdist" | cut -d' ' -f1)
sed -e "s/@VERSION@/$version/g" -e "s/@SHA256@/$sha/g" scripts/zoshyt.rb.in >dist/zoshyt.rb
ls -l dist
