#!/usr/bin/env bash
set -euo pipefail

root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
version=1.20261126.1
tag="meko-v${version}"
archive="meko-${version}-darwin-arm64.tar.gz"
assets="$root/.local/meko-$version"
digest=a0d0e4ca04ccb1755c9a4924cf8578e48f191f66a792b1b17ea15d241ed759ab

if [[ "$(uname -s)-$(uname -m)" != Darwin-arm64 ]]; then
  printf '%s\n' 'This bootstrap targets macOS arm64. See docs/reproduce.md for manual setup.' >&2
  exit 1
fi

for program in curl tar shasum patch make go node npm; do
  command -v "$program" >/dev/null || { printf 'Install %s first.\n' "$program" >&2; exit 1; }
done

mkdir -p "$root/.local"
lock="$root/.local/meko-bootstrap.lock"
mkdir "$lock" || { printf 'Another Meko bootstrap is in progress.\n' >&2; exit 1; }
stage=
cleanup() {
  if [[ -n "$stage" ]]; then rm -rf -- "$stage"; fi
  rmdir "$lock"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -x "$assets/bin/meko-handoff" && -f "$assets/web-ui/index.html" ]]; then
  printf 'Patched Meko is already available.\n'
  exit 0
fi
if [[ -e "$assets" ]]; then
  printf 'Move the incomplete Meko directory out of .local and retry.\n' >&2
  exit 1
fi
stage="$(mktemp -d "$root/.local/meko-stage.XXXXXXXX")"
curl -fLS "https://github.com/yugabyte/meko/releases/download/$tag/$archive" -o "$stage/$archive"
printf '%s  %s\n' "$digest" "$stage/$archive" | shasum -a 256 -c -
curl -fLS "https://codeload.github.com/yugabyte/meko/tar.gz/refs/tags/$tag" -o "$stage/source.tgz"
tar -xzf "$stage/$archive" -C "$stage"
tar -xzf "$stage/source.tgz" -C "$stage"
source_tree="$stage/meko-$tag"
patch -d "$source_tree" -p1 < "$root/app/meko-reported-usage.patch"
make -C "$source_tree/src/meko" "VERSION=$version-handoff.1" build web_ui
release="$stage/meko-$version"
cp -p "$source_tree/src/meko/bin/meko" "$release/bin/meko-handoff"
cp -R "$source_tree/src/meko/web_ui/dist" "$release/web-ui"
mv "$release" "$assets"
printf 'Patched Meko is ready.\n'
