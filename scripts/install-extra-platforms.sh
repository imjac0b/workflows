#!/usr/bin/env bash
# Stream-extract WatchOS.platform and AppleTVOS.platform from the MiniMillionaire GHCR image
# directly into an existing iDroid macOS rootfs without forking xcodebuild-linux-action-arm64.
# Usage: install-extra-platforms.sh <idroid_root> [platform ...]
set -euo pipefail

ROOT="${1:?usage: install-extra-platforms.sh <idroid_root> [platform ...]}"
shift || true
if [[ "$#" -eq 0 ]]; then
  PLATFORMS=("WatchOS.platform" "AppleTVOS.platform")
else
  PLATFORMS=("$@")
fi

PLAT_DIR="$ROOT/Applications/Xcode.app/Contents/Developer/Platforms"
mkdir -p "$PLAT_DIR"

MISSING=()
for plat in "${PLATFORMS[@]}"; do
  if [[ -d "$PLAT_DIR/$plat" ]]; then
    echo "[extra-platforms] $plat already present."
  else
    MISSING+=("$plat")
  fi
done

if [[ "${#MISSING[@]}" -eq 0 ]]; then
  echo "[extra-platforms] All requested platforms already installed."
  exit 0
fi

echo "[extra-platforms] Installing: ${MISSING[*]}"
WORK="$(mktemp -d "${RUNNER_TEMP:-/tmp}/extra-plat.XXXXXXXX")"
trap 'rm -rf -- "$WORK"' EXIT

git clone --depth 1 https://github.com/owngoal-dev/xcodebuild-linux-action-arm64.git "$WORK/xb-action"
cd "$WORK/xb-action/tools/tart-xcode-extract"

go mod download github.com/blacktop/go-apfs
APFS_SRC="$(go list -m -f '{{.Dir}}' github.com/blacktop/go-apfs)"
cp -R "$APFS_SRC" "$WORK/go-apfs-patched"
chmod -R u+w "$WORK/go-apfs-patched"
python3 - "$WORK/go-apfs-patched/reader.go" <<'PY'
import pathlib, sys
p = pathlib.Path(sys.argv[1])
s = p.read_text()
assert "readerChunkSize+1" in s, "readerChunkSize+1 not found"
p.write_text(s.replace("readerChunkSize+1", "readerChunkSize+4096"))
PY

python3 - main.go "${MISSING[@]}" <<'PY'
import pathlib, sys

p = pathlib.Path(sys.argv[1])
platforms = sys.argv[2:]
s = p.read_text()

old_roots = '''\t\troots := []rootSpec{
\t\t\t{src: xcodeAppPath, dst: "Applications/Xcode.app"},
\t\t\t{src: "/Library/Developer/PrivateFrameworks", dst: "Library/Developer/PrivateFrameworks"},
\t\t\t{src: "/Library/Apple", dst: "Library/Apple"},
\t\t}'''
assert old_roots in s, "roots block not found in tart-xcode-extract/main.go"

new_entries = "\n".join(
    f'\t\t\t{{src: xcodeAppPath + "/Contents/Developer/Platforms/{plat}", dst: "Applications/Xcode.app/Contents/Developer/Platforms/{plat}"}},'
    for plat in platforms
)
new_roots = "\t\troots := []rootSpec{\n" + new_entries + "\n\t\t}"
s = s.replace(old_roots, new_roots, 1)

old_call = 'streamSubtreeToTar(dataReader, tw, rp.src, rp.dst, shouldSkipXcodePath, false)'
assert old_call in s, "streamSubtreeToTar call not found in tart-xcode-extract/main.go"
new_call = (
    'streamSubtreeToTar(dataReader, tw, rp.src, rp.dst, '
    'func(rel string) bool { return strings.Contains(rel, "/DeviceSupport/") }, false)'
)
s = s.replace(old_call, new_call, 1)

p.write_text(s)
print(f"Patched tart-xcode-extract/main.go for platforms: {platforms}")
PY

go mod edit -replace=github.com/blacktop/go-apfs="$WORK/go-apfs-patched"
CGO_ENABLED=1 go build -trimpath -o "$WORK/tart-xcode-extract" .
go mod edit -dropreplace=github.com/blacktop/go-apfs

mkdir -p "$WORK/tart-cache"
"$WORK/tart-xcode-extract" \
  --tag auto \
  --cache-dir "$WORK/tart-cache" \
  --max-cache-chunks 70 \
  --out-tar - \
  | tar -xf - -C "$ROOT"

for plat in "${MISSING[@]}"; do
  if [[ ! -d "$PLAT_DIR/$plat" ]]; then
    echo "error: $plat was not extracted to $PLAT_DIR/$plat" >&2
    exit 1
  fi
  echo "[extra-platforms] Installed $plat ($(du -sh "$PLAT_DIR/$plat" | cut -f1))"
done
