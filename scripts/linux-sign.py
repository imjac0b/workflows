#!/usr/bin/env python3
"""Sign iOS/macOS .app bundles on Linux using fastlane match credentials and rcodesign.

Decrypts a cloned fastlane match repository with MATCH_PASSWORD, matches and embeds
provisioning profiles (.mobileprovision / .provisionprofile), extracts each profile's
Entitlements XML plist, signs nested binaries/bundles bottom-up with rcodesign, and
packages the result into an .ipa (iOS) or Flat .pkg (macOS).
"""

from __future__ import annotations

import argparse
import os
import plistlib
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",  # MH_MAGIC
    b"\xfe\xed\xfa\xcf",  # MH_MAGIC_64
    b"\xce\xfa\xed\xfe",  # MH_CIGAM
    b"\xcf\xfa\xed\xfe",  # MH_CIGAM_64
    b"\xca\xfe\xba\xbe",  # FAT_MAGIC
    b"\xbe\xba\xfe\xca",  # FAT_CIGAM
}

NESTED_BUNDLE_SUFFIXES = (
    ".framework",
    ".xpc",
    ".appex",
    ".app",
    ".bundle",
    ".plugin",
    ".vst3",
    ".clap",
    ".component",
    ".kext",
    ".qlgenerator",
)

PROFILE_TYPE_DIRS = {
    "appstore": "appstore",
    "adhoc": "adhoc",
    "development": "development",
    "enterprise": "enterprise",
}

CERT_TYPE_DIRS = {
    "appstore": "distribution",
    "adhoc": "distribution",
    "development": "development",
    "enterprise": "enterprise",
}


class SigningError(RuntimeError):
    """Raised when Linux signing or packaging fails."""


def log(msg: str) -> None:
    print(f"[linux-sign] {msg}", file=sys.stderr, flush=True)


def run_cmd(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        cmd,
        input=input_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=merged_env,
        check=False,
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        stdout = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = stderr or stdout or f"exit code {proc.returncode}"
        raise SigningError(f"Command failed ({cmd[0]}): {detail}")
    return proc


def is_macho_file(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as fh:
            magic = fh.read(4)
        return magic in MACHO_MAGICS
    except OSError:
        return False


def is_shebang_script(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open("rb") as fh:
            return fh.read(2) == b"#!"
    except OSError:
        return False


def fix_bundle_permissions(bundle_path: Path) -> int:
    fixed = 0
    for root, _dirs, files in os.walk(bundle_path):
        for fname in files:
            p = Path(root) / fname
            if p.is_symlink():
                continue
            if is_macho_file(p) or is_shebang_script(p):
                mode = p.stat().st_mode
                target_mode = mode | 0o111 | 0o444
                if not (mode & stat.S_IXUSR):
                    os.chmod(p, target_mode)
                    fixed += 1
    return fixed


def read_bundle_info(bundle_path: Path, platform: str) -> dict:
    candidates = (
        [bundle_path / "Contents" / "Info.plist", bundle_path / "Info.plist"]
        if platform == "macos"
        else [bundle_path / "Info.plist", bundle_path / "Contents" / "Info.plist"]
    )
    for info_path in candidates:
        if info_path.is_file():
            with info_path.open("rb") as fh:
                data = plistlib.load(fh)
            if isinstance(data, dict):
                return data
    raise SigningError(f"Info.plist not found in {bundle_path}")


def is_nested_bundle(path: Path) -> bool:
    return (
        path.is_dir()
        and not path.is_symlink()
        and path.name.lower().endswith(NESTED_BUNDLE_SUFFIXES)
    )


def collect_bottom_up_targets(bundle_path: Path, platform: str) -> list[Path]:
    """Return signing targets in strict bottom-up order (innermost before outer)."""
    root_resolved = bundle_path.resolve()
    root_info = read_bundle_info(root_resolved, platform)
    root_exec_name = str(root_info.get("CFBundleExecutable", ""))
    root_exec_path = (
        root_resolved / "Contents" / "MacOS" / root_exec_name
        if platform == "macos"
        else root_resolved / root_exec_name
    )

    nested_bundles: list[Path] = []
    inner_binaries: list[Path] = []

    for cur_root, dirs, files in os.walk(root_resolved):
        cur_path = Path(cur_root)
        for d in dirs:
            dp = cur_path / d
            if is_nested_bundle(dp):
                nested_bundles.append(dp)
        for f in files:
            fp = cur_path / f
            if fp.is_symlink() or not is_macho_file(fp):
                continue
            if root_exec_name and fp == root_exec_path:
                continue
            if platform == "macos" and fp.parent == root_resolved / "Contents" / "MacOS":
                continue
            inner_binaries.append(fp)

    inner_binaries.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)
    nested_bundles.sort(key=lambda p: (len(p.parts), str(p)), reverse=True)

    standalone_binaries: list[Path] = []
    for binary in inner_binaries:
        parent_bundle = next((nb for nb in nested_bundles if nb in binary.parents), None)
        if parent_bundle is not None:
            if binary.parent == parent_bundle / "Contents" / "MacOS":
                continue
            if binary.parent == parent_bundle and binary.name == parent_bundle.stem:
                continue
            if (
                parent_bundle.suffix.lower() == ".framework"
                and binary.name == parent_bundle.stem
            ):
                continue
        standalone_binaries.append(binary)

    ordered: list[Path] = []
    seen: set[Path] = set()
    for item in [*standalone_binaries, *nested_bundles, root_resolved]:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def decrypt_match_file(encrypted_path: Path, password: str, out_path: Path) -> Path:
    """Decrypt a fastlane match file encrypted with OpenSSL AES-256-CBC (V2 or V1)."""
    raw = encrypted_path.read_bytes()

    # Check if already plaintext (PEM cert/key or DER PKCS#7 provisioning profile).
    if raw.startswith((b"-----BEGIN ", b"\x30\x82")):
        out_path.write_bytes(raw)
        os.chmod(out_path, 0o600)
        return out_path

    env = {"MATCH_SIGN_PASS": password}
    attempts = [
        ["openssl", "enc", "-aes-256-cbc", "-d", "-a", "-md", "sha256", "-pbkdf2", "-pass", "env:MATCH_SIGN_PASS"],
        ["openssl", "enc", "-aes-256-cbc", "-d", "-a", "-md", "sha256", "-pass", "env:MATCH_SIGN_PASS"],
        ["openssl", "enc", "-aes-256-cbc", "-d", "-a", "-md", "md5", "-pass", "env:MATCH_SIGN_PASS"],
    ]

    for cmd in attempts:
        proc = run_cmd(cmd, env=env, input_bytes=raw, check=False)
        if proc.returncode == 0 and proc.stdout:
            out_path.write_bytes(proc.stdout)
            os.chmod(out_path, 0o600)
            return out_path

    raise SigningError(f"Failed to decrypt match file: {encrypted_path.name}")


def parse_provisioning_profile(profile_path: Path) -> dict:
    """Extract the XML plist dictionary from a .mobileprovision or .provisionprofile."""
    raw = profile_path.read_bytes()
    # Strip CMS signature via OpenSSL without needing macOS `security cms`.
    proc = run_cmd(
        ["openssl", "smime", "-inform", "der", "-verify", "-noverify"],
        input_bytes=raw,
        check=False,
    )
    plist_bytes = proc.stdout if proc.returncode == 0 and b"<plist" in proc.stdout else raw
    start = plist_bytes.find(b"<?xml")
    if start == -1:
        start = plist_bytes.find(b"<plist")
    end = plist_bytes.rfind(b"</plist>")
    if start == -1 or end == -1:
        raise SigningError(f"Could not extract plist from provisioning profile: {profile_path.name}")
    data = plistlib.loads(plist_bytes[start : end + len(b"</plist>")])
    if not isinstance(data, dict):
        raise SigningError(f"Invalid provisioning profile plist: {profile_path.name}")
    return data


def _profile_matches_bundle_id(profile_data: dict, bundle_id: str) -> int:
    """Return match priority (2=exact, 1=wildcard, 0=no match)."""
    entitlements = profile_data.get("Entitlements")
    if not isinstance(entitlements, dict):
        return 0
    app_id = str(
        entitlements.get("application-identifier")
        or entitlements.get("com.apple.application-identifier")
        or ""
    )
    if not app_id:
        return 0
    # Strip "<TEAMID>." prefix if present.
    parts = app_id.split(".", 1)
    pattern = parts[1] if len(parts) == 2 else app_id
    if pattern == bundle_id:
        return 2
    if pattern.endswith(".*") and bundle_id.startswith(pattern[:-1]):
        return 1
    if pattern == "*":
        return 1
    return 0


def find_matching_profile(
    profiles: list[tuple[Path, dict]],
    bundle_id: str,
) -> tuple[Path, dict] | None:
    best: tuple[int, Path, dict] | None = None
    for path, data in profiles:
        score = _profile_matches_bundle_id(data, bundle_id)
        if score > 0 and (best is None or score > best[0]):
            best = (score, path, data)
    return (best[1], best[2]) if best else None


def load_profiles(
    match_dir: Path,
    profile_type: str,
    platform: str,
    password: str,
    work_dir: Path,
) -> list[tuple[Path, dict]]:
    type_dir = PROFILE_TYPE_DIRS.get(profile_type, profile_type)
    profiles_root = match_dir / "profiles" / type_dir
    if not profiles_root.is_dir():
        raise SigningError(f"Match profiles directory not found: profiles/{type_dir}")

    ext = ".provisionprofile" if platform == "macos" else ".mobileprovision"
    out_dir = work_dir / "profiles"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)

    loaded: list[tuple[Path, dict]] = []
    for candidate in sorted(profiles_root.glob(f"*{ext}")):
        decrypted = out_dir / candidate.name
        decrypt_match_file(candidate, password, decrypted)
        data = parse_provisioning_profile(decrypted)
        loaded.append((decrypted, data))

    if not loaded:
        raise SigningError(f"No {ext} profiles found in profiles/{type_dir}")
    return loaded


def _cert_to_pem(cert_path: Path, pem_path: Path) -> Path:
    raw = cert_path.read_bytes()
    if b"-----BEGIN CERTIFICATE-----" in raw:
        pem_path.write_bytes(raw)
    else:
        run_cmd(["openssl", "x509", "-inform", "der", "-in", str(cert_path), "-out", str(pem_path)])
    os.chmod(pem_path, 0o600)
    return pem_path


def _is_valid_pkcs12(p12_path: Path, password: str) -> bool:
    proc = run_cmd(
        ["openssl", "pkcs12", "-info", "-noout", "-in", str(p12_path), "-passin", "env:P12_TEST_PASS"],
        env={"P12_TEST_PASS": password},
        check=False,
    )
    return proc.returncode == 0


def prepare_signing_p12(
    match_dir: Path,
    cert_subdir: str,
    match_password: str,
    work_dir: Path,
    export_password: str,
) -> Path:
    """Decrypt match cert + key and return a single PKCS#12 file usable by rcodesign."""
    certs_root = match_dir / "certs" / cert_subdir
    if not certs_root.is_dir():
        raise SigningError(f"Match certs directory not found: certs/{cert_subdir}")

    p12_candidates = sorted(certs_root.glob("*.p12"))
    if not p12_candidates:
        raise SigningError(f"No .p12 signing key found in certs/{cert_subdir}")

    sec_dir = work_dir / f"cert-{cert_subdir}"
    sec_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(sec_dir, 0o700)

    p12_enc = p12_candidates[-1]
    cert_id = p12_enc.stem
    cer_enc = certs_root / f"{cert_id}.cer"
    if not cer_enc.is_file():
        cer_candidates = sorted(certs_root.glob("*.cer"))
        cer_enc = cer_candidates[-1] if cer_candidates else Path()

    p12_dec = sec_dir / f"{cert_id}.raw.p12"
    decrypt_match_file(p12_enc, match_password, p12_dec)

    final_p12 = sec_dir / f"{cert_id}.p12"
    # Case 1: already a valid PKCS#12 archive (no password or match password).
    for candidate_pw in ("", match_password):
        if _is_valid_pkcs12(p12_dec, candidate_pw):
            if candidate_pw == "" and export_password:
                # Re-wrap with export_password so rcodesign gets a consistent password file.
                key_pem = sec_dir / f"{cert_id}.key.pem"
                cert_pem = sec_dir / f"{cert_id}.cert.pem"
                run_cmd(
                    ["openssl", "pkcs12", "-in", str(p12_dec), "-nocerts", "-nodes", "-passin", "pass:", "-out", str(key_pem)]
                )
                run_cmd(
                    ["openssl", "pkcs12", "-in", str(p12_dec), "-clcerts", "-nokeys", "-passin", "pass:", "-out", str(cert_pem)]
                )
                os.chmod(key_pem, 0o600)
                os.chmod(cert_pem, 0o600)
                run_cmd(
                    [
                        "openssl", "pkcs12", "-export",
                        "-inkey", str(key_pem),
                        "-in", str(cert_pem),
                        "-out", str(final_p12),
                        "-passout", "env:P12_EXPORT_PASS",
                    ],
                    env={"P12_EXPORT_PASS": export_password},
                )
                os.chmod(final_p12, 0o600)
                return final_p12
            if candidate_pw == export_password:
                shutil.copy2(p12_dec, final_p12)
                os.chmod(final_p12, 0o600)
                return final_p12

    # Case 2: fastlane match stored a bare PEM/DER private key in *.p12 alongside *.cer.
    if not cer_enc.is_file():
        raise SigningError(f"Matching .cer file not found for {p12_enc.name} in certs/{cert_subdir}")

    cer_dec = sec_dir / f"{cert_id}.cer"
    decrypt_match_file(cer_enc, match_password, cer_dec)
    cert_pem = _cert_to_pem(cer_dec, sec_dir / f"{cert_id}.cert.pem")

    key_pem = sec_dir / f"{cert_id}.key.pem"
    raw_key = p12_dec.read_bytes()
    if b"PRIVATE KEY" in raw_key:
        key_pem.write_bytes(raw_key)
    else:
        run_cmd(["openssl", "pkey", "-inform", "der", "-in", str(p12_dec), "-out", str(key_pem)])
    os.chmod(key_pem, 0o600)

    run_cmd(
        [
            "openssl", "pkcs12", "-export",
            "-inkey", str(key_pem),
            "-in", str(cert_pem),
            "-out", str(final_p12),
            "-passout", "env:P12_EXPORT_PASS",
        ],
        env={"P12_EXPORT_PASS": export_password},
    )
    os.chmod(final_p12, 0o600)
    return final_p12


def write_entitlements_xml(profile_data: dict, out_path: Path) -> Path:
    entitlements = profile_data.get("Entitlements")
    if not isinstance(entitlements, dict):
        raise SigningError("Provisioning profile has no Entitlements dictionary")
    data = plistlib.dumps(entitlements, fmt=plistlib.FMT_XML)
    out_path.write_bytes(data)
    os.chmod(out_path, 0o600)
    return out_path


def rcodesign_sign(
    target: Path,
    *,
    rcodesign: str,
    p12_path: Path,
    p12_password_file: Path,
    hardened_runtime: bool,
    entitlements_path: Path | None,
    timestamp: bool,
) -> None:
    cmd = [
        rcodesign,
        "sign",
        "--p12-file",
        str(p12_path),
        "--p12-password-file",
        str(p12_password_file),
    ]
    if timestamp:
        cmd.extend(["--timestamp-url", "http://timestamp.apple.com/ts01"])
    if hardened_runtime:
        cmd.extend(["--code-signature-flags", "runtime"])
    if entitlements_path is not None:
        cmd.extend(["--entitlements-xml-path", str(entitlements_path)])
    cmd.append(str(target))
    run_cmd(cmd)


def sign_app_bundle(
    app_path: Path,
    *,
    platform: str,
    profiles: list[tuple[Path, dict]],
    rcodesign: str,
    p12_path: Path,
    p12_password_file: Path,
    work_dir: Path,
) -> None:
    fixed = fix_bundle_permissions(app_path)
    if fixed:
        log(f"Restored executable bit on {fixed} file(s) in {app_path.name}")

    targets = collect_bottom_up_targets(app_path, platform)
    root_resolved = app_path.resolve()
    ent_dir = work_dir / "entitlements"
    ent_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ent_dir, 0o700)

    log(f"Signing {app_path.name} bottom-up ({len(targets)} target(s), platform={platform})")
    for idx, target in enumerate(targets):
        entitlements_path: Path | None = None
        if target == root_resolved or (target.is_dir() and target.suffix.lower() in (".appex", ".app")):
            info = read_bundle_info(target, platform)
            bundle_id = str(info.get("CFBundleIdentifier", ""))
            matched = find_matching_profile(profiles, bundle_id) if bundle_id else None
            if matched is None and target == root_resolved:
                raise SigningError(
                    f"No matching provisioning profile found for bundle identifier: {bundle_id or '<empty>'}"
                )
            if matched is not None:
                profile_file, profile_data = matched
                dest = (
                    target / "Contents" / "embedded.provisionprofile"
                    if platform == "macos"
                    else target / "embedded.mobileprovision"
                )
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(profile_file, dest)
                entitlements_path = write_entitlements_xml(
                    profile_data, ent_dir / f"ent-{idx}.plist"
                )
                log(f"Embedded profile for {bundle_id} in {target.name}")

        rcodesign_sign(
            target,
            rcodesign=rcodesign,
            p12_path=p12_path,
            p12_password_file=p12_password_file,
            hardened_runtime=(platform == "macos"),
            entitlements_path=entitlements_path,
            timestamp=(platform == "macos"),
        )


def package_ipa(app_path: Path, ipa_out: Path) -> Path:
    """Create an .ipa zip with Payload/<App>.app preserving symlinks and POSIX modes."""
    ipa_out.parent.mkdir(parents=True, exist_ok=True)
    tmp_ipa = ipa_out.with_suffix(".ipa.tmp")
    app_name = app_path.name
    root_resolved = app_path.resolve()

    with zipfile.ZipFile(tmp_ipa, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for cur_root, dirs, files in os.walk(root_resolved):
            cur_path = Path(cur_root)
            for name in sorted(dirs):
                dpath = cur_path / name
                rel = dpath.relative_to(root_resolved)
                arcname = f"Payload/{app_name}/{rel.as_posix()}"
                if dpath.is_symlink():
                    zi = zipfile.ZipInfo(arcname)
                    zi.create_system = 3  # Unix
                    zi.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(zi, os.readlink(dpath))
                else:
                    zi = zipfile.ZipInfo(arcname + "/")
                    zi.create_system = 3
                    zi.external_attr = (stat.S_IFDIR | 0o755) << 16
                    zf.writestr(zi, b"")
            for name in sorted(files):
                fpath = cur_path / name
                rel = fpath.relative_to(root_resolved)
                arcname = f"Payload/{app_name}/{rel.as_posix()}"
                st = fpath.lstat()
                zi = zipfile.ZipInfo(arcname)
                zi.create_system = 3
                zi.external_attr = (st.st_mode & 0xFFFF) << 16
                if stat.S_ISLNK(st.st_mode):
                    zf.writestr(zi, os.readlink(fpath))
                else:
                    zi.compress_type = zipfile.ZIP_DEFLATED
                    zf.writestr(zi, fpath.read_bytes())

    os.replace(tmp_ipa, ipa_out)
    log(f"Packaged IPA: {ipa_out} ({ipa_out.stat().st_size} bytes)")
    return ipa_out


def package_macos_pkg(
    unsigned_pkg: Path | None,
    pkg_out: Path,
    *,
    rcodesign: str,
    installer_p12: Path | None,
    installer_password_file: Path | None,
) -> Path:
    """Sign a macOS Flat .pkg produced by productbuild using rcodesign."""
    if unsigned_pkg is None or not unsigned_pkg.is_file():
        raise SigningError("macOS unsigned .pkg is required for signing")
    pkg_out.parent.mkdir(parents=True, exist_ok=True)
    if installer_p12 is None or installer_password_file is None:
        raise SigningError("mac_installer_distribution certificate is required to sign macOS .pkg")
    cmd = [
        rcodesign,
        "sign",
        "--p12-file",
        str(installer_p12),
        "--p12-password-file",
        str(installer_password_file),
        "--timestamp-url",
        "http://timestamp.apple.com/ts01",
        str(unsigned_pkg),
        str(pkg_out),
    ]
    run_cmd(cmd)
    log(f"Signed PKG: {pkg_out} ({pkg_out.stat().st_size} bytes)")
    return pkg_out


def resolve_rcodesign(configured: str) -> str:
    if configured and Path(configured).is_file():
        return configured
    found = shutil.which(configured or "rcodesign")
    if not found:
        raise SigningError("rcodesign binary not found on PATH")
    return found


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", required=True, help="Path to unsigned .app bundle")
    parser.add_argument("--match-dir", required=True, help="Path to cloned fastlane match repo")
    parser.add_argument("--platform", required=True, choices=["ios", "macos"])
    parser.add_argument("--profile-type", default="appstore", choices=sorted(PROFILE_TYPE_DIRS))
    parser.add_argument("--output", required=True, help="Destination .ipa (iOS) or .pkg (macOS) path")
    parser.add_argument("--unsigned-pkg", default="", help="Unsigned Flat .pkg path (macOS only)")
    parser.add_argument("--rcodesign", default="rcodesign", help="Path to rcodesign binary")
    parser.add_argument(
        "--stage-signed-app",
        default="",
        help="Optional directory/path to leave the signed macOS .app before running productbuild",
    )
    parser.add_argument(
        "--sign-only",
        action="store_true",
        help="Only sign the .app bundle in place (skip .ipa/.pkg packaging)",
    )
    parser.add_argument(
        "--sign-pkg-only",
        action="store_true",
        help="Only sign --unsigned-pkg into --output using mac_installer_distribution",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    match_password = os.environ.get("MATCH_PASSWORD", "")
    if not match_password:
        raise SigningError("MATCH_PASSWORD environment variable is required")

    rcodesign = resolve_rcodesign(args.rcodesign)
    match_dir = Path(args.match_dir).resolve()
    app_path = Path(args.app).resolve()
    out_path = Path(args.output).resolve()

    work_dir = Path(tempfile.mkdtemp(prefix="linux-sign-"))
    os.chmod(work_dir, 0o700)
    try:
        export_password = secrets.token_hex(24)
        pw_file = work_dir / "p12.pass"
        pw_file.write_text(export_password, encoding="utf-8")
        os.chmod(pw_file, 0o600)

        if args.sign_pkg_only:
            installer_p12 = prepare_signing_p12(
                match_dir, "mac_installer_distribution", match_password, work_dir, export_password
            )
            package_macos_pkg(
                Path(args.unsigned_pkg).resolve() if args.unsigned_pkg else None,
                out_path,
                rcodesign=rcodesign,
                installer_p12=installer_p12,
                installer_password_file=pw_file,
            )
            return 0

        if not app_path.is_dir():
            raise SigningError(f"App bundle not found: {app_path}")

        cert_subdir = CERT_TYPE_DIRS.get(args.profile_type, "distribution")
        p12_path = prepare_signing_p12(
            match_dir, cert_subdir, match_password, work_dir, export_password
        )
        profiles = load_profiles(
            match_dir, args.profile_type, args.platform, match_password, work_dir
        )
        sign_app_bundle(
            app_path,
            platform=args.platform,
            profiles=profiles,
            rcodesign=rcodesign,
            p12_path=p12_path,
            p12_password_file=pw_file,
            work_dir=work_dir,
        )

        if args.sign_only:
            return 0

        if args.platform == "ios":
            package_ipa(app_path, out_path)
        else:
            if not args.unsigned_pkg:
                raise SigningError(
                    "macOS packaging requires --unsigned-pkg (or pass --sign-only first, then run productbuild + --sign-pkg-only)"
                )
            installer_p12 = prepare_signing_p12(
                match_dir, "mac_installer_distribution", match_password, work_dir, export_password
            )
            package_macos_pkg(
                Path(args.unsigned_pkg).resolve(),
                out_path,
                rcodesign=rcodesign,
                installer_p12=installer_p12,
                installer_password_file=pw_file,
            )
        return 0
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SigningError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
