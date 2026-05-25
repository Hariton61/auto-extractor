#!/usr/bin/env python3
"""
auto_extract.py — 自动化批量解压整理器

通过读取文件头 magic number 判断真实类型，调用 7-Zip 命令行解压，
支持递归解压、密码池、自动后缀修正、JSONL 日志。

依赖: 7z / 7zz / 7za 命令行工具
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, List, Dict, Set, Tuple

# ── Constants ────────────────────────────────────────────────────────────────

ZIP_CONTAINER_EXTENSIONS = {
    ".docx", ".xlsx", ".pptx", ".epub", ".apk", ".jar",
    ".ipa", ".kmz", ".odt", ".ods", ".odp",
}

ZIP_SIG = b"\x50\x4B\x03\x04"        # ZIP local file header
ZIP_EOCD_SIG = b"\x50\x4B\x05\x06"   # ZIP End of Central Directory
SEVEN_ZIP_SIG = b"\x37\x7A\xBC\xAF\x27\x1C"
RAR_SIG = b"\x52\x61\x72\x21\x1A\x07"

SFX_SCAN_SIZE = 5 * 1024 * 1024      # 5 MB from beginning
SFX_TAIL_SCAN = 65536                # 64 KB from end
DEFAULT_MAX_DEPTH = 3
READ_HEADER_SIZE = 256               # bytes to read for type detection

PASSWORD_ERROR_PATTERNS = [
    re.compile(rb"wrong password", re.IGNORECASE),
    re.compile(rb"cannot open encrypted", re.IGNORECASE),
    re.compile(rb"encrypted", re.IGNORECASE),
    re.compile(rb"data error in encrypted", re.IGNORECASE),
    re.compile(rb"corrupt.*password", re.IGNORECASE),
    re.compile(rb"missing password", re.IGNORECASE),
]

# ── Data Classes ─────────────────────────────────────────────────────────────

@dataclass
class DetectedType:
    category: str       # archive / video / audio / image / document / unknown
    subtype: str        # zip / 7z / mp4 / jpg / pdf ...
    extension: str      # .zip / .mp4 / .jpg ...
    confidence: str     # high / medium / low
    description: str = ""


@dataclass
class TaskStats:
    scanned: int = 0
    extracted: int = 0
    failed: int = 0
    renamed: int = 0
    skipped: int = 0
    kept: int = 0
    password_prompts: int = 0


# ── Logging ──────────────────────────────────────────────────────────────────

class Logger:
    def __init__(self, log_path: Path):
        self._path = log_path
        self._fh = open(log_path, "a", encoding="utf-8")

    def event(self, **kwargs):
        kwargs["ts"] = datetime.now().isoformat()
        self._fh.write(json.dumps(kwargs, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self):
        self._fh.close()


_logger: Optional[Logger] = None


def log_event(**kwargs):
    if _logger:
        _logger.event(**kwargs)


# ── Magic Number Detection ───────────────────────────────────────────────────

def _check_archive(data: bytes) -> Optional[DetectedType]:
    if data[:4] == ZIP_SIG:
        return DetectedType("archive", "zip", ".zip", "high", "ZIP archive")
    if data[:6] == SEVEN_ZIP_SIG:
        return DetectedType("archive", "7z", ".7z", "high", "7-Zip archive")
    if data[:7] == RAR_SIG + b"\x00":
        return DetectedType("archive", "rar", ".rar", "high", "RAR4 archive")
    if data[:8] == RAR_SIG + b"\x01\x00":
        return DetectedType("archive", "rar5", ".rar", "high", "RAR5 archive")
    if data[:2] == b"\x1F\x8B":
        return DetectedType("archive", "gzip", ".gz", "high", "GZip archive")
    if data[:3] == b"\x42\x5A\x68":
        return DetectedType("archive", "bzip2", ".bz2", "high", "BZip2 archive")
    if data[:6] == b"\xFD\x37\x7A\x58\x5A\x00":
        return DetectedType("archive", "xz", ".xz", "high", "XZ archive")
    return None


def _check_iso_base(data: bytes) -> Optional[DetectedType]:
    """Check for ISO Base Media File Format (MP4/MOV/M4A)."""
    if len(data) < 16:
        return None
    if data[4:8] != b"ftyp":
        return None
    brand = data[8:12]

    if brand in (b"M4A ", b"M4B ", b"M4P "):
        return DetectedType("audio", "m4a", ".m4a", "high", "M4A audio")
    if brand == b"qt  ":
        return DetectedType("video", "mov", ".mov", "high", "QuickTime movie")
    # isom / mp42 / avc1 / M4V / 3gp5 / MSNV
    return DetectedType("video", "mp4", ".mp4", "high", "MP4 video")


def _check_riff(data: bytes) -> Optional[DetectedType]:
    """Check RIFF-based formats: AVI, WAV, WebP."""
    if len(data) < 12 or data[:4] != b"RIFF":
        return None
    fmt = data[8:12]
    if fmt == b"AVI ":
        return DetectedType("video", "avi", ".avi", "high", "AVI video")
    if fmt == b"WAVE":
        return DetectedType("audio", "wav", ".wav", "high", "WAV audio")
    if fmt == b"WEBP":
        return DetectedType("image", "webp", ".webp", "high", "WebP image")
    return None


def _check_mkv(data: bytes) -> Optional[DetectedType]:
    if data[:4] == b"\x1A\x45\xDF\xA3":
        return DetectedType("video", "mkv", ".mkv", "high", "Matroska/WebM container")
    return None


def _check_flac(data: bytes) -> Optional[DetectedType]:
    if data[:4] == b"\x66\x4C\x61\x43":
        return DetectedType("audio", "flac", ".flac", "high", "FLAC audio")
    return None


def _check_ogg(data: bytes) -> Optional[DetectedType]:
    if data[:4] == b"\x4F\x67\x67\x53":
        return DetectedType("audio", "ogg", ".ogg", "high", "OGG container")
    return None


def _check_mp3(data: bytes) -> Optional[DetectedType]:
    """MP3 detection: ID3v2 tag or MPEG frame sync."""
    if len(data) < 3:
        return None
    # ID3v2 header
    if data[:3] == b"ID3":
        return DetectedType("audio", "mp3", ".mp3", "high", "MP3 audio (ID3v2)")
    # MPEG frame sync bits: 11 ones
    if len(data) < 2:
        return None
    if data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
        # Layer bits must not be 00 (reserved)
        if (data[1] & 0x06) != 0x00:
            return DetectedType("audio", "mp3", ".mp3", "high", "MP3 audio")
        else:
            return DetectedType("audio", "mp3", ".mp3", "medium", "MP3 audio (tentative)")
    return None


def _check_images(data: bytes) -> Optional[DetectedType]:
    if data[:3] == b"\xFF\xD8\xFF":
        return DetectedType("image", "jpg", ".jpg", "high", "JPEG image")
    if data[:8] == b"\x89\x50\x4E\x47\x0D\x0A\x1A\x0A":
        return DetectedType("image", "png", ".png", "high", "PNG image")
    if data[:4] == b"\x47\x49\x46\x38":
        return DetectedType("image", "gif", ".gif", "high", "GIF image")
    # BMP (after the above since BMP signature is short)
    if data[:2] == b"\x42\x4D":
        return DetectedType("image", "bmp", ".bmp", "high", "BMP image")
    return None


def _check_pdf(data: bytes) -> Optional[DetectedType]:
    if data[:4] == b"\x25\x50\x44\x46":
        return DetectedType("document", "pdf", ".pdf", "high", "PDF document")
    return None


# Ordered from most to least specific / reliable
_DETECTORS = [
    _check_archive,
    _check_iso_base,
    _check_riff,
    _check_mkv,
    _check_flac,
    _check_ogg,
    _check_images,
    _check_pdf,
    _check_mp3,  # last among specific detectors
]


def detect_file_type(path: Path) -> DetectedType:
    """
    Read file header and return DetectedType by matching magic numbers.
    Does NOT trust file extension.
    """
    if not path.is_file():
        return DetectedType("unknown", "unknown", "", "low", "not a regular file")

    try:
        file_size = path.stat().st_size
        if file_size == 0:
            return DetectedType("unknown", "unknown", "", "low", "empty file")

        read_size = min(READ_HEADER_SIZE, file_size)
        with open(path, "rb") as fh:
            data = fh.read(read_size)

        for detector in _DETECTORS:
            result = detector(data)
            if result is not None:
                return result

        # Last resort: check MP3 with lower confidence (MPEG sync might false-match)
        if len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0:
            return DetectedType("audio", "mp3", ".mp3", "low", "possibly MP3 audio")

        return DetectedType("unknown", "unknown", "", "low", "unrecognized signature")

    except (OSError, PermissionError) as e:
        return DetectedType("unknown", "unknown", "", "low", f"read error: {e}")


# ── ZIP Container Check ──────────────────────────────────────────────────────

def is_zip_container(path: Path) -> bool:
    """Check if this path has a known ZIP-based container extension."""
    return path.suffix.lower() in ZIP_CONTAINER_EXTENSIONS


def is_archive_candidate(path: Path, detected: Optional[DetectedType] = None) -> bool:
    """
    Returns True if this file should be considered for extraction.
    Archives are candidates, but ZIP containers (.docx etc.) are NOT.
    .exe files require SFX signature detection since they start with MZ header.
    """
    # .exe must go through SFX detection first (they start with MZ, not archive magic)
    if path.suffix.lower() == ".exe":
        return looks_like_sfx_archive(path)

    if detected is None:
        detected = detect_file_type(path)
    if detected.category != "archive":
        return False
    if is_zip_container(path):
        return False
    return True


# ── SFX Detection ────────────────────────────────────────────────────────────

def _find_signature_in_data(data: bytes, sig: bytes) -> bool:
    return sig in data


def looks_like_sfx_archive(path: Path) -> bool:
    """
    Check if a .exe file might be a self-extracting archive.
    Scans first 5MB for 7z / ZIP / RAR signatures, plus last 64KB for ZIP EOCD.
    Returns True only if signatures found — actual verification is done via 7z t.
    """
    if path.suffix.lower() != ".exe":
        return False

    try:
        file_size = path.stat().st_size
        if file_size < 64:
            return False

        with open(path, "rb") as fh:
            # Scan beginning
            head = fh.read(min(SFX_SCAN_SIZE, file_size))
            if _find_signature_in_data(head, SEVEN_ZIP_SIG):
                return True
            if _find_signature_in_data(head, ZIP_SIG):
                return True
            if _find_signature_in_data(head, RAR_SIG):
                return True

            # Scan tail for ZIP EOCD
            tail_offset = max(0, file_size - SFX_TAIL_SCAN)
            fh.seek(tail_offset)
            tail = fh.read(SFX_TAIL_SCAN)
            if _find_signature_in_data(tail, ZIP_EOCD_SIG):
                return True

        return False

    except OSError:
        return False


# ── 7z Binary Discovery ─────────────────────────────────────────────────────

SEVEN_Z_BINARIES = ["7z", "7zz", "7za"]


def find_7z_binary(user_path: Optional[str] = None) -> str:
    """Find 7z binary. User-specified path takes priority, then system PATH."""
    if user_path:
        p = Path(user_path).expanduser().resolve()
        if p.is_file():
            return str(p)
        # Try as directory + binary name
        for name in SEVEN_Z_BINARIES:
            candidate = p / name
            if candidate.is_file():
                return str(candidate)
        raise FileNotFoundError(f"7z binary not found at: {user_path}")

    for name in SEVEN_Z_BINARIES:
        found = shutil.which(name)
        if found:
            return found

    # Common install paths
    common_paths = [
        "/usr/local/bin/7z", "/usr/local/bin/7zz",
        "/opt/homebrew/bin/7z", "/opt/homebrew/bin/7zz",
        "C:\\Program Files\\7-Zip\\7z.exe",
        "C:\\Program Files (x86)\\7-Zip\\7z.exe",
    ]
    for p in common_paths:
        if Path(p).is_file():
            return p

    raise FileNotFoundError(
        "No 7z binary found. Install p7zip / 7-Zip or use --7z to specify path."
    )


# ── 7z Operations ────────────────────────────────────────────────────────────

def _run_7z(seven_z: str, args: list, timeout: int = 600) -> subprocess.CompletedProcess:
    """Run 7z command. stdin=DEVNULL prevents interactive password prompts from hanging."""
    cmd = [seven_z] + args
    try:
        return subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"7z command timed out after {timeout}s: {' '.join(cmd)}")
    except FileNotFoundError:
        raise RuntimeError(f"7z binary not found: {seven_z}")


def _is_password_error(stderr: bytes, stdout: bytes) -> bool:
    """Check if 7z output indicates a password-related error."""
    combined = stderr + stdout
    for pattern in PASSWORD_ERROR_PATTERNS:
        if pattern.search(combined):
            return True
    return False


def run_7z_test(seven_z: str, archive: Path, password: Optional[str] = None) -> Tuple[bool, Optional[str]]:
    """
    Run '7z t' to test an archive. Returns (success, error_reason).
    error_reason is 'password' if it appears to be a password issue.
    """
    args = ["t", str(archive)]
    # Always pass -p to prevent 7z from reading /dev/tty
    if password:
        args.append(f"-p{password}")
    else:
        args.append('-p""')

    try:
        result = _run_7z(seven_z, args)
        if result.returncode == 0:
            return True, None
        if _is_password_error(result.stderr, result.stdout):
            return False, "password"
        return False, "other"
    except RuntimeError as e:
        return False, str(e)


def run_7z_extract(
    seven_z: str, archive: Path, output_dir: Path, password: Optional[str] = None
) -> Tuple[bool, Optional[str]]:
    """
    Run '7z x' to extract an archive. Returns (success, error_reason).
    Uses -aou to auto-rename on collision.
    """
    output_dir.mkdir(parents=True, exist_ok=True)

    args = ["x", str(archive), f"-o{output_dir}", "-y"]
    # Always pass -p to prevent 7z from reading /dev/tty
    if password:
        args.append(f"-p{password}")
    else:
        args.append('-p""')

    # -aou: auto-rename extracting file on collision
    args.append("-aou")

    try:
        result = _run_7z(seven_z, args)
        if result.returncode in (0, 1):  # 1 = warnings but OK
            return True, None
        if _is_password_error(result.stderr, result.stdout):
            return False, "password"
        # Some archive corruption might look like password errors
        return False, "failed"
    except RuntimeError as e:
        return False, str(e)


# ── Password Handling ────────────────────────────────────────────────────────

class PasswordPool:
    def __init__(self, initial_password: Optional[str] = None):
        self._passwords: List[str] = []
        if initial_password:
            self._passwords.append(initial_password)

    @property
    def passwords(self) -> List[str]:
        return list(self._passwords)

    def add(self, password: str):
        if password not in self._passwords:
            self._passwords.append(password)

    def has_any(self) -> bool:
        return len(self._passwords) > 0


def _prompt_password() -> Optional[str]:
    """Prompt user for password on console. Returns None if user cancels."""
    try:
        import getpass
        pw = getpass.getpass("  Enter archive password (or leave blank to skip): ")
        return pw.strip() if pw.strip() else None
    except (EOFError, KeyboardInterrupt):
        return None


# ── File Extension Normalization ─────────────────────────────────────────────

def normalize_file_extension(path: Path, detected: Optional[DetectedType] = None) -> Path:
    """
    Fix file extension based on detected type.
    - No extension + known type → add correct extension
    - Wrong extension (non-container) → fix
    - ZIP container extension → keep
    - Low confidence → keep
    Returns the new path (may be same as input).
    """
    if detected is None:
        detected = detect_file_type(path)

    if detected.category == "unknown" or detected.confidence == "low":
        log_event(event="keep", file=str(path), type=f"{detected.category}:{detected.subtype}",
                  reason="low_confidence")
        return path

    current_ext = path.suffix.lower()
    target_ext = detected.extension.lower()

    # Already correct
    if current_ext == target_ext:
        return path

    # ZIP container: keep original extension
    if detected.subtype == "zip" and is_zip_container(path):
        log_event(event="keep", file=str(path), type="archive:zip",
                  reason="zip_container_extension")
        return path

    # No extension: add
    if not current_ext:
        new_path = path.with_suffix(target_ext)
        log_event(event="rename", _from=str(path), to=str(new_path),
                  type=f"{detected.category}:{detected.subtype}",
                  confidence=detected.confidence)
        return new_path

    # Wrong extension: fix (but be conservative with .exe → let SFX logic handle it)
    if current_ext == ".exe":
        # SFX handling is done at extraction time, don't rename here
        log_event(event="keep", file=str(path), type=f"{detected.category}:{detected.subtype}",
                  reason="exe_sfx_deferred")
        return path

    if detected.confidence == "high":
        new_path = path.with_suffix(target_ext)
        log_event(event="rename", _from=str(path), to=str(new_path),
                  type=f"{detected.category}:{detected.subtype}",
                  confidence=detected.confidence)
        return new_path

    # Medium confidence with no extension: still fix
    if detected.confidence == "medium" and not current_ext:
        new_path = path.with_suffix(target_ext)
        log_event(event="rename", _from=str(path), to=str(new_path),
                  type=f"{detected.category}:{detected.subtype}",
                  confidence=detected.confidence)
        return new_path

    return path


# ── File Utilities ───────────────────────────────────────────────────────────

def hash_file(path: Path) -> str:
    """SHA-256 hash of file content."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def snapshot_files(directory: Path) -> Set[Path]:
    """Return set of all file paths under directory."""
    if not directory.exists():
        return set()
    return {p.resolve() for p in directory.rglob("*") if p.is_file()}


def safe_rename(src: Path, dst: Path) -> Path:
    """Rename src to dst. If dst exists, generate a unique name."""
    if not dst.exists():
        src.rename(dst)
        return dst

    stem = dst.stem
    ext = dst.suffix
    parent = dst.parent
    counter = 1
    while True:
        candidate = parent / f"{stem}_{counter}{ext}"
        if not candidate.exists():
            src.rename(candidate)
            return candidate
        counter += 1
        if counter > 1000:
            raise RuntimeError(f"Too many name collisions for: {dst}")


# ── Main Processing Pipeline ─────────────────────────────────────────────────

def collect_initial_candidates(input_dir: Path, stats: TaskStats) -> List[Path]:
    """Scan input_dir and return list of archive candidates."""
    candidates = []
    all_files = sorted(input_dir.rglob("*"))
    for f in all_files:
        if not f.is_file():
            continue
        stats.scanned += 1
        detected = detect_file_type(f)
        if is_archive_candidate(f, detected):
            candidates.append(f)
            log_event(event="detect_archive", file=str(f),
                      type=f"{detected.category}:{detected.subtype}",
                      confidence=detected.confidence)
        elif detected.category == "archive" and is_zip_container(f):
            log_event(event="keep", file=str(f), type="archive:zip",
                      reason="zip_container_extension")
            stats.kept += 1
        else:
            log_event(event="skip", file=str(f),
                      type=f"{detected.category}:{detected.subtype}",
                      reason="not_archive")
            stats.skipped += 1
    return candidates


def _cleanup_intermediate_archive(
    archive_path: Path, output_dir: Path, depth: int, verbose: bool = False
) -> None:
    """Delete an intermediate archive after successful extraction, with safety checks."""
    try:
        resolved = archive_path.resolve()
        resolved_out = output_dir.resolve()
    except (OSError, ValueError):
        log_event(event="delete_temp_archive_failed", file=str(archive_path),
                  depth=depth, reason="path_resolution_error")
        return

    # Safety: must be within output_dir (the task-specific extracted_* directory).
    # Anything inside this directory was produced by this task, not original input.
    out_str = str(resolved_out)
    if not (str(resolved).startswith(out_str + "/") or resolved == resolved_out):
        log_event(event="delete_temp_archive_failed", file=str(archive_path),
                  depth=depth, reason="not_in_output_dir")
        return

    try:
        archive_path.unlink()
        log_event(event="delete_temp_archive", file=str(archive_path), depth=depth)
        if verbose:
            print(f"    Cleaned up intermediate archive: {archive_path.name}")
    except OSError as e:
        log_event(event="delete_temp_archive_failed", file=str(archive_path),
                  depth=depth, reason=str(e))


def _cleanup_intermediate_dir(
    dir_path: Path, output_dir: Path, depth: int, verbose: bool = False
) -> None:
    """Delete an intermediate directory after all archives within have been processed."""
    try:
        resolved = dir_path.resolve()
        resolved_out = output_dir.resolve()
    except (OSError, ValueError):
        return

    # Safety: must be within output_dir and not the output root
    out_str = str(resolved_out)
    if not (str(resolved).startswith(out_str + "/") or resolved == resolved_out):
        return
    if resolved == resolved_out:
        return

    if not dir_path.is_dir():
        return

    try:
        shutil.rmtree(dir_path)
        log_event(event="delete_temp_dir", directory=str(dir_path), depth=depth)
        if verbose:
            print(f"    Cleaned up intermediate directory: {dir_path.name}/")
    except OSError as e:
        log_event(event="delete_temp_dir_failed", directory=str(dir_path),
                  depth=depth, reason=str(e))


def process_extract_queue(
    seven_z: str,
    queue: List[Path],
    output_dir: Path,
    password_pool: PasswordPool,
    stats: TaskStats,
    processed_hashes: Set[str],
    current_depth: int,
    verbose: bool = False,
    dry_run: bool = False,
    fix_extensions: bool = True,
) -> List[Path]:
    """Process one depth level of extraction. Returns new candidates for next depth."""
    new_candidates = []
    successfully_extracted: List[Path] = []
    before = snapshot_files(output_dir)

    for i, archive_path in enumerate(queue, 1):
        file_hash = hash_file(archive_path)
        if file_hash and file_hash in processed_hashes:
            log_event(event="skip", file=str(archive_path), reason="duplicate_hash")
            stats.skipped += 1
            # Intermediate archives skipped by dedup still need cleanup
            if current_depth > 0:
                successfully_extracted.append(archive_path)
            continue

        print(f"  [{i}/{len(queue)}] Extracting: {archive_path.name} ... ", end="", flush=True)

        if dry_run:
            print("[DRY-RUN] would extract")
            stats.extracted += 1
            log_event(event="extract_success", archive=str(archive_path),
                      depth=current_depth, dry_run=True)
            continue

        # For .exe: if file starts with MZ (PE header), verify via 7z t.
        # If file already has archive magic (7z/ZIP/RAR), it's just misnamed, extract directly.
        if archive_path.suffix.lower() == ".exe" and not dry_run:
            with open(archive_path, "rb") as _fh:
                _head = _fh.read(2)
            if _head == b"MZ":
                ok, reason = run_7z_test(seven_z, archive_path)
                if not ok and reason == "password":
                    for pw in password_pool.passwords:
                        ok, reason = run_7z_test(seven_z, archive_path, password=pw)
                        if ok:
                            break
                if not ok:
                    print("SKIPPED (not a valid SFX archive)")
                    stats.skipped += 1
                    log_event(event="skip", file=str(archive_path),
                              reason="exe_not_valid_sfx")
                    continue

        success, reason = _extract_with_password_fallback(
            seven_z, archive_path, output_dir, password_pool, verbose
        )

        if success:
            print("OK")
            stats.extracted += 1
            if file_hash:
                processed_hashes.add(file_hash)
            log_event(event="extract_success", archive=str(archive_path),
                      depth=current_depth)
            if current_depth > 0:
                successfully_extracted.append(archive_path)
        elif reason == "password":
            print("PASSWORD REQUIRED")
            pw = _prompt_password()
            if pw:
                password_pool.add(pw)
                stats.password_prompts += 1
                # Retry with the new password
                success2, reason2 = run_7z_extract(seven_z, archive_path, output_dir, pw)
                if success2:
                    print(f"  [{i}/{len(queue)}] Retry: {archive_path.name} ... OK")
                    stats.extracted += 1
                    if file_hash:
                        processed_hashes.add(file_hash)
                    log_event(event="extract_success", archive=str(archive_path),
                              depth=current_depth)
                    if current_depth > 0:
                        successfully_extracted.append(archive_path)
                else:
                    print(f"  [{i}/{len(queue)}] Retry: {archive_path.name} ... FAILED")
                    stats.failed += 1
                    log_event(event="extract_failed", archive=str(archive_path),
                              depth=current_depth, reason=reason2)
            else:
                stats.failed += 1
                log_event(event="extract_failed", archive=str(archive_path),
                          depth=current_depth, reason="password_skipped")
        else:
            print(f"FAILED ({reason})")
            stats.failed += 1
            log_event(event="extract_failed", archive=str(archive_path),
                      depth=current_depth, reason=reason)

    # Post-extraction: detect new files and fix extensions
    after = snapshot_files(output_dir)
    new_files = [f for f in after if f not in before]

    if new_files:
        print(f"\n  Post-processing {len(new_files)} new file(s)...")
        for f in sorted(new_files):
            detected = detect_file_type(f)
            if fix_extensions:
                new_path = normalize_file_extension(f, detected)
            else:
                new_path = f
            if new_path != f:
                try:
                    new_path = safe_rename(f, new_path)
                except OSError as e:
                    print(f"    WARNING: rename failed for {f}: {e}")
                    new_path = f
                stats.renamed += 1
            else:
                stats.kept += 1

            # Re-detect after rename
            re_detected = detect_file_type(new_path)
            if is_archive_candidate(new_path, re_detected):
                new_candidates.append(new_path)
                log_event(event="detect_archive", file=str(new_path),
                          type=f"{re_detected.category}:{re_detected.subtype}",
                          confidence=re_detected.confidence,
                          source="extracted")

    # Clean up intermediate archives after successful extraction
    if successfully_extracted and not dry_run:
        parent_dirs = set()
        out_resolved = output_dir.resolve()
        for archive_path in successfully_extracted:
            _cleanup_intermediate_archive(archive_path, output_dir,
                                          current_depth, verbose)
            # Collect parent dirs for cleanup (must be inside output_dir, not root)
            try:
                parent = archive_path.resolve().parent
                if parent != out_resolved and str(parent).startswith(str(out_resolved) + "/"):
                    parent_dirs.add(parent)
            except (OSError, ValueError):
                pass

        # Clean up parent directories — deepest first
        for parent_dir in sorted(parent_dirs, key=lambda p: len(str(p)), reverse=True):
            _cleanup_intermediate_dir(parent_dir, output_dir,
                                      current_depth, verbose)

    return new_candidates


def _extract_with_password_fallback(
    seven_z: str,
    archive: Path,
    output_dir: Path,
    password_pool: PasswordPool,
    verbose: bool = False,
) -> Tuple[bool, Optional[str]]:
    """Try to extract with empty password, then pool passwords."""
    # Try empty password first
    success, reason = run_7z_extract(seven_z, archive, output_dir, password=None)
    if success:
        return True, None
    if reason != "password":
        return False, reason

    # Try pool passwords
    for pw in password_pool.passwords:
        success, reason = run_7z_extract(seven_z, archive, output_dir, password=pw)
        if success:
            return True, None
        if reason != "password":
            return False, reason

    return False, "password"


# ── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="auto_extract — 自动化批量解压整理器",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python auto_extract.py ./downloads ./output
  python auto_extract.py ./archives ./out --recursive --password secret123
  python auto_extract.py ./archives ./out --7z /usr/local/bin/7zz --verbose
  python auto_extract.py ./archives ./out --dry-run
        """,
    )
    p.add_argument("input_dir", type=str, help="要扫描的输入目录")
    p.add_argument("output_dir", type=str, help="输出根目录")
    p.add_argument("--7z", dest="seven_z_path", type=str, default=None,
                   help="7z / 7zz / 7za 可执行文件路径")
    p.add_argument("--password", type=str, default=None,
                   help="初始密码（加入密码池）")
    p.add_argument("--recursive", action="store_true", default=False,
                   help="启用递归解压")
    p.add_argument("--max-depth", type=int, default=DEFAULT_MAX_DEPTH,
                   help=f"最大递归深度，默认 {DEFAULT_MAX_DEPTH}")
    p.add_argument("--fix-extensions", action="store_true", default=True,
                   dest="fix_extensions",
                   help="自动修正文件后缀（默认启用）")
    p.add_argument("--no-fix-extensions", action="store_false",
                   dest="fix_extensions",
                   help="禁用自动后缀修正")
    p.add_argument("--dry-run", action="store_true", default=False,
                   help="只扫描和输出计划，不实际解压")
    p.add_argument("--verbose", action="store_true", default=False,
                   help="输出详细日志")
    return p


def main():
    parser = build_parser()
    args = parser.parse_args()

    input_dir = Path(args.input_dir).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()

    if not input_dir.is_dir():
        print(f"ERROR: input_dir does not exist or is not a directory: {input_dir}")
        sys.exit(1)

    # Find 7z
    try:
        seven_z = find_7z_binary(args.seven_z_path)
    except FileNotFoundError as e:
        if not args.dry_run:
            print(f"ERROR: {e}")
            sys.exit(1)
        seven_z = "7z"  # placeholder for dry-run

    # Create task output directory
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    task_dir = output_dir / f"extracted_{ts}"

    if args.dry_run:
        print(f"[DRY-RUN] Would create task directory: {task_dir}")
    else:
        task_dir.mkdir(parents=True, exist_ok=True)

    # Initialize logger
    global _logger
    if args.dry_run:
        log_path = Path(tempfile.gettempdir()) / "_extract_log_dryrun.jsonl"
    else:
        log_path = task_dir / "_extract_log.jsonl"
    _logger = Logger(log_path)

    # State
    password_pool = PasswordPool(args.password)
    stats = TaskStats()
    processed_hashes: Set[str] = set()

    print("=" * 60)
    print("auto_extract — 自动化批量解压整理器")
    print("=" * 60)
    print(f"  Input:      {input_dir}")
    print(f"  Output:     {task_dir}")
    print(f"  7z binary:  {seven_z}")
    print(f"  Recursive:  {args.recursive} (max depth: {args.max_depth})")
    print(f"  Fix ext:    {args.fix_extensions}")
    print(f"  Dry run:    {args.dry_run}")
    print(f"  Password:   {'<set>' if args.password else '<not set>'}")
    print()

    log_event(event="start_task", input_dir=str(input_dir), output_dir=str(task_dir),
              recursive=args.recursive, max_depth=args.max_depth,
              dry_run=args.dry_run, seven_z=seven_z)

    try:
        # Phase 1: Initial scan
        print("Phase 1: Scanning input directory...")
        queue = collect_initial_candidates(input_dir, stats)
        print(f"  Scanned: {stats.scanned}, Archives: {len(queue)}, "
              f"Skipped: {stats.skipped}, Kept: {stats.kept}")
        print()

        if not queue:
            print("No archive candidates found. Nothing to extract.")
        else:
            # Phase 2: Extract
            max_depth = args.max_depth if args.recursive else 0
            for depth in range(max_depth + 1):
                if not queue:
                    break

                depth_label = f"(depth {depth})" if args.recursive else ""
                print(f"Phase 2: Extracting {len(queue)} archive(s) {depth_label}")
                log_event(event="recursive_depth_start", depth=depth, count=len(queue))

                queue = process_extract_queue(
                    seven_z=seven_z,
                    queue=queue,
                    output_dir=task_dir,
                    password_pool=password_pool,
                    stats=stats,
                    processed_hashes=processed_hashes,
                    current_depth=depth,
                    verbose=args.verbose,
                    dry_run=args.dry_run,
                    fix_extensions=args.fix_extensions,
                )

                log_event(event="recursive_depth_end", depth=depth,
                          new_candidates=len(queue))
                print()

        # Phase 3: Summary
        print("=" * 60)
        print("Task Summary")
        print("=" * 60)
        print(f"  Scanned:           {stats.scanned}")
        print(f"  Extracted:         {stats.extracted}")
        print(f"  Failed:            {stats.failed}")
        print(f"  Renamed:           {stats.renamed}")
        print(f"  Skipped:           {stats.skipped}")
        print(f"  Kept (no change):  {stats.kept}")
        print(f"  Password prompts:  {stats.password_prompts}")
        print(f"  Log:               {log_path}")
        print()

        log_event(event="task_summary",
                  scanned=stats.scanned, extracted=stats.extracted,
                  failed=stats.failed, renamed=stats.renamed,
                  skipped=stats.skipped, kept=stats.kept,
                  password_prompts=stats.password_prompts)

    except KeyboardInterrupt:
        print("\n\nInterrupted by user.")
        log_event(event="task_interrupted")
        sys.exit(130)
    except Exception as e:
        print(f"\nFATAL ERROR: {e}")
        log_event(event="task_error", error=str(e))
        if args.verbose:
            import traceback
            traceback.print_exc()
        sys.exit(1)
    finally:
        if _logger:
            _logger.close()

    # Final status
    if stats.failed > 0:
        print(f"Completed with {stats.failed} failure(s). Check log for details.")
    else:
        print("All tasks completed successfully.")


if __name__ == "__main__":
    main()
