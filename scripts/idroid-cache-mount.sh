#!/usr/bin/env bash
# Helpers for caching /tmp/idroid-work across ARM64 Linux GitHub Actions runs.
# Usage:
#   idroid-cache-mount.sh stage-runners <work_dir> <action_runner_path> <unmount_script_path>
#   idroid-cache-mount.sh mount <work_dir> <project_dir>
#   idroid-cache-mount.sh prepare-save <work_dir>
set -euo pipefail

cmd="${1:-}"
work_dir="${2:-/tmp/idroid-work}"

case "$cmd" in
  stage-runners)
    runner_src="${3:?runner source path required}"
    unmount_src="$(dirname "$runner_src")/unmount-workspace.sh"
    mkdir -p "$work_dir/bin"
    cp -f "$runner_src" "$work_dir/bin/run-xcodebuild-linux.sh"
    chmod +x "$work_dir/bin/run-xcodebuild-linux.sh"
    if [[ -f "$unmount_src" ]]; then
      cp -f "$unmount_src" "$work_dir/bin/unmount-workspace.sh"
      chmod +x "$work_dir/bin/unmount-workspace.sh"
    fi
    ;;

  mount)
    project_dir="${3:?project_dir required}"
    root="$work_dir/root"
    ikernel="$work_dir/build-ikernel/ikernel"
    runner="$work_dir/bin/run-xcodebuild-linux.sh"
    unmount_tmpl="$work_dir/bin/unmount-workspace.sh"

    if [[ ! -x "$ikernel" || ! -d "$root" || ! -x "$runner" ]]; then
      echo "error: cached iDroid layout is incomplete under $work_dir" >&2
      exit 1
    fi

    target="$root/work/workspace"
    mkdir -p "$target" "$root/private/tmp"
    if mountpoint -q "$target"; then
      echo "error: workspace already mounted at $target" >&2
      exit 1
    fi

    cleanup="$(mktemp "${RUNNER_TEMP:-/tmp}/idroid-unmount.XXXXXXXX")"
    sudo mount --bind "$project_dir" "$target"
    trap 'sudo umount -- "$target" || true' ERR
    mount_id="$(findmnt -nro ID -M "$target")"
    printf 'target=%q\nmount_id=%q\n' "$target" "$mount_id" > "$cleanup"
    if [[ -f "$unmount_tmpl" ]]; then
      cat "$unmount_tmpl" >> "$cleanup"
    else
      cat >> "$cleanup" <<'EOF'
set -euo pipefail
current_id="$(findmnt -nro ID -M "$target" 2>/dev/null || true)"
if [[ -n "$current_id" && "$current_id" == "$mount_id" ]]; then
  sudo umount -- "$target"
fi
EOF
    fi
    trap - ERR

    if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
      {
        printf 'root=%s\n' "$root"
        printf 'ikernel=%s\n' "$ikernel"
        printf 'runner=%s\n' "$runner"
        printf 'cleanup=%s\n' "$cleanup"
      } >> "$GITHUB_OUTPUT"
    fi
    echo "Mounted cached iDroid workspace ($project_dir -> /work/workspace)."
    ;;

  prepare-save)
    # Remove per-run scratch files before caching; caller must unmount /work/workspace first.
    target="$work_dir/root/work/workspace"
    if mountpoint -q "$target" 2>/dev/null; then
      echo "error: refusing to prepare cache while $target is still mounted" >&2
      exit 1
    fi
    rm -f "$work_dir/root/work/run.sh" "$work_dir/root/work/run.log" "$work_dir/root/work/run.rc" "$work_dir/root/work/run.rc.tmp"
    rm -rf "$work_dir/firmware" "$work_dir/iDroid" "$work_dir/go"
    echo "Prepared $work_dir for cache save."
    ;;

  *)
    echo "usage: $0 stage-runners|mount|prepare-save <work_dir> [...]" >&2
    exit 2
    ;;
esac
