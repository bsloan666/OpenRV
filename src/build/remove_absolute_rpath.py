#!/usr/bin/env python

# *****************************************************************************
# Copyright (c) 2020 Autodesk, Inc.
# All rights reserved.
#
# SPDX-License-Identifier: Apache-2.0
#
# *****************************************************************************
import argparse
import concurrent.futures
import logging
import os
import pathlib
import shutil
import stat
from pathlib import Path
import subprocess
import threading


future_lock = threading.Lock()

# Path prefixes that identify a Homebrew-provided dylib. Homebrew on Apple
# Silicon lives under /opt/homebrew, on Intel under /usr/local. Any Mach-O
# whose LC_LOAD_DYLIB points inside one of these trees will not resolve on
# a machine that does not have the same Homebrew formula installed, so we
# copy the dylib into the bundle and rewrite the load command to @rpath.
HOMEBREW_PATH_PREFIXES = (
    "/opt/homebrew/",
    "/usr/local/opt/",
    "/usr/local/Cellar/",
    "/usr/local/lib/",
)

# Set of Homebrew dylibs already staged into the bundle during this run, to
# short-circuit the transitive recursion (A -> B -> A cycles, and diamonds
# where many dylibs reference the same Homebrew formula).
_bundled_homebrew_libs = set()
_bundled_homebrew_libs_lock = threading.Lock()

# Configure logging.
logging.basicConfig(format="-- %(message)s")
logger = logging.getLogger().setLevel(logging.INFO)


def get_object_files(target):
    target = Path(target)

    if target.is_dir():
        for root, dirs, files in os.walk(target):
            for f in files:
                path = Path(root) / f

                file_type = subprocess.check_output(["file", "-bh", path])
                if file_type.startswith(b"Mach-O"):
                    yield str(path.absolute())
    else:
        yield target


def get_rpaths(object_file_path):
    otool_output = subprocess.check_output(["otool", "-l", object_file_path]).decode().splitlines()

    i = 0
    while i < len(otool_output):
        otool_line = otool_output[i].strip()
        i += 1

        if otool_line == "":
            continue

        if otool_line.split()[-1] == "LC_RPATH":
            for y in range(i, i + 2):
                rpath_line = otool_output[y].split()

                if rpath_line[0] == "path":
                    yield rpath_line[1]
                    break


def get_shared_library_paths(object_file_path):
    otool_output = subprocess.check_output(["otool", "-L", object_file_path]).decode().splitlines()

    i = 0

    while i < len(otool_output):
        otool_line = otool_output[i].strip()
        i += 1
        if "(compatibility version" in otool_line:
            yield otool_line.split("(compatibility")[0].strip()


def delete_rpath(object_file_path, rpath):
    delete_rpath_command = [
        "install_name_tool",
        "-delete_rpath",
        rpath,
        object_file_path,
    ]
    result = subprocess.run(delete_rpath_command, capture_output=True, text=True)
    # Don't fail if the rpath doesn't exist (can happen during incremental rebuilds)
    if result.returncode != 0:
        if "no LC_RPATH load command" not in result.stderr:
            # Only fail for actual errors, not missing rpaths
            result.check_returncode()
        else:
            logging.info(f"\tRpath {rpath} not found in {object_file_path}, skipping")


def change_shared_library_path(object_file_path, old_library_path):
    new_library_path = f"@rpath/{os.path.basename(old_library_path)}"

    change_shared_library_path_command = [
        "install_name_tool",
        "-change",
        old_library_path,
        new_library_path,
        object_file_path,
    ]
    subprocess.run(change_shared_library_path_command).check_returncode()

    return new_library_path


def is_homebrew_path(library_path):
    """True if library_path lives inside a Homebrew install tree."""
    return library_path.startswith(HOMEBREW_PATH_PREFIXES)


def ensure_writable(object_file_path):
    """
    install_name_tool and codesign both open their target with O_RDWR
    and fail with EACCES / "Permission denied" if the user-write bit is
    clear. Homebrew ships dylibs as 0o444, and CMake's
    FILE(COPY ... USE_SOURCE_PERMISSIONS) preserves that when staging
    them into the bundle. Any leftover framework files from a previous
    Qt5 stage tree will hit the same wall. Force user-write before we
    start mutating the file so those inputs don't derail the install.
    """
    try:
        st = os.stat(object_file_path)
        if not (st.st_mode & stat.S_IWUSR):
            os.chmod(object_file_path, st.st_mode | stat.S_IWUSR)
    except OSError as e:
        logging.warning(f"Could not chmod +w {object_file_path}: {e}")


def find_bundle_lib_dir(object_file_path):
    """
    Given a Mach-O inside an .app bundle, return the bundle's
    Contents/lib/ directory (the canonical spot for bundled shared libs
    on macOS). Returns None if the file does not appear to be inside a
    Mach-O bundle -- callers should then skip Homebrew bundling.
    """
    p = Path(object_file_path).resolve()
    for parent in p.parents:
        if parent.name == "Contents":
            lib = parent / "lib"
            if lib.is_dir():
                return lib
    return None


def set_install_name(object_file_path, new_id):
    """
    Rewrite a Mach-O's LC_ID_DYLIB. Used after copying a Homebrew dylib
    into the bundle so downstream referrers see @rpath/<basename> instead
    of the original /opt/homebrew/... path.
    """
    subprocess.run(
        ["install_name_tool", "-id", new_id, object_file_path],
        check=True,
    )


def add_rpath_if_missing(object_file_path, new_rpath):
    """
    Add an LC_RPATH entry if it isn't already present. install_name_tool
    -add_rpath fails when the rpath duplicates an existing one; we treat
    that specific failure as a no-op.
    """
    result = subprocess.run(
        ["install_name_tool", "-add_rpath", new_rpath, object_file_path],
        capture_output=True, text=True,
    )
    if result.returncode != 0 and "would duplicate path" not in result.stderr:
        # Any other failure is real; surface it via a warning rather than
        # aborting the whole install so we don't punish the user for one
        # oddball Mach-O.
        logging.warning(
            f"install_name_tool -add_rpath {new_rpath} failed on {object_file_path}: "
            f"{result.stderr.strip()}"
        )


def bundle_homebrew_dylib(source_homebrew_path, bundle_lib_dir):
    """
    Copy a Homebrew-provided dylib into <bundle>/Contents/lib, adjust its
    install name to @rpath/<basename>, ensure it has an rpath pointing at
    its own directory so it can find sibling deps, and then recursively
    do the same for any Homebrew dylibs *it* references. Returns True if
    the file is now present in the bundle (either freshly copied or was
    already there), False if we couldn't source it.

    Idempotent across concurrent callers via _bundled_homebrew_libs and a
    per-basename lock discipline: once a name is claimed we do not copy
    over it again.
    """
    basename = os.path.basename(source_homebrew_path)
    dest = bundle_lib_dir / basename

    with _bundled_homebrew_libs_lock:
        if str(dest) in _bundled_homebrew_libs:
            return dest.exists()
        _bundled_homebrew_libs.add(str(dest))

    # If a file with this name already lives in Contents/lib we assume it
    # is either a prior bundling of the same dep or a locally built dep
    # with the same name. Either way leave it alone.
    if dest.exists():
        logging.info(f"\t\tHomebrew dep {basename} already present in bundle, reusing")
        return True

    # Homebrew paths are typically symlinks pointing at the versioned file
    # in Cellar; resolve so we copy the real Mach-O rather than a dangling
    # link (dangling links break code signing).
    try:
        resolved_source = Path(source_homebrew_path).resolve(strict=True)
    except (FileNotFoundError, OSError):
        logging.warning(
            f"\t\tCannot resolve Homebrew dylib {source_homebrew_path}; leaving "
            f"reference untouched. The installed app will fail to launch on any "
            f"machine that does not have this formula installed."
        )
        return False

    logging.info(f"\t\tBundling Homebrew dep: {resolved_source} -> {dest}")
    shutil.copy2(resolved_source, dest)

    # copy2 preserves the source's read-only bit, and Homebrew dylibs are
    # commonly 0o444. Later install_name_tool + codesign passes need
    # write permission, so make it writable.
    ensure_writable(str(dest))

    # Set the install name so anything that later links against this
    # bundled dylib resolves via @rpath rather than the original
    # /opt/homebrew path baked in by Homebrew's build.
    set_install_name(str(dest), f"@rpath/{basename}")

    # Ensure this dylib can resolve its own sibling deps out of the same
    # Contents/lib directory. @loader_path is enough because we bundle
    # transitive Homebrew deps alongside the parent.
    add_rpath_if_missing(str(dest), "@loader_path")

    # Recurse: the freshly-copied dylib may itself have LC_LOAD_DYLIB
    # entries pointing back into /opt/homebrew for its own deps. Bundle
    # those too and rewrite its load commands so it resolves them from
    # inside the bundle. This also handles the case where the referrer
    # dylib we came from will not itself be re-scanned (e.g. we were
    # invoked from a leaf Mach-O whose fix_rpath loop has already run).
    bundle_homebrew_deps_transitively(str(dest), bundle_lib_dir)

    # Sign the freshly-modified file. codesign_adhoc handles failure
    # non-fatally, matching how we treat existing bundle files.
    codesign_adhoc(str(dest))
    return True


def bundle_homebrew_deps_transitively(object_file_path, bundle_lib_dir):
    """
    Walk the shared-library dependencies of object_file_path. For every
    LC_LOAD_DYLIB that points into a Homebrew tree, bundle the referenced
    dylib into the .app and rewrite the load command in
    object_file_path to @rpath/<basename>.
    """
    for library_path in get_shared_library_paths(object_file_path):
        if not is_homebrew_path(library_path):
            continue

        # Frameworks are architecturally different from loose dylibs:
        # they live inside a directory bundle with a Versions/ layout
        # and an Info.plist, and dyld / codesign expect that structure.
        # Blindly copying the inner Mach-O into Contents/lib would
        # produce a broken framework. In practice the only Homebrew
        # framework references we see here come from dead Qt5 plugins
        # left behind by a prior Qt5 staged build; Qt6 will not load
        # them, so leaving the reference untouched is safe.
        if ".framework/" in library_path:
            logging.info(
                f"\tSkipping Homebrew framework reference (not a loose dylib): "
                f"{library_path}"
            )
            continue

        # get_shared_library_paths returns the LC_ID entry first; skip
        # rewriting a dylib's own install name via -change (that would be
        # a no-op anyway, since -change only touches LC_LOAD_DYLIB).
        if os.path.basename(library_path) == os.path.basename(object_file_path):
            continue

        if bundle_homebrew_dylib(library_path, bundle_lib_dir):
            new_library_path = change_shared_library_path(object_file_path, library_path)
            logging.info(
                f"\tHomebrew library path: {library_path} (Changed to {new_library_path})"
            )


def codesign_adhoc(object_file_path):
    """
    Re-apply an ad-hoc code signature after install_name_tool has mutated
    a Mach-O's LC_RPATH / LC_LOAD_DYLIB / LC_ID_DYLIB load commands.

    On Apple Silicon every mapped Mach-O page is verified by the kernel
    against the hashes embedded in LC_CODE_SIGNATURE. install_name_tool
    changes those pages but only auto-re-signs binaries whose existing
    signature was emitted by the linker (flags=0x20002). Binaries signed
    with explicit ad-hoc signatures (flags=0x2, e.g. Homebrew packages)
    are left with a stale signature after mutation, and dyld then dies
    with SIGKILL "CODESIGNING Invalid Page" on the next launch. Force an
    ad-hoc re-sign here so this is safe for every kind of input.
    """
    codesign_command = [
        "codesign",
        "--force",
        "--sign",
        "-",
        object_file_path,
    ]
    result = subprocess.run(codesign_command, capture_output=True, text=True)
    if result.returncode != 0:
        # Non-fatal: some Mach-Os (rare) may refuse re-signing. Log so we
        # can see it in the install output but keep going -- an already
        # valid signature is preferable to aborting the entire install.
        logging.warning(
            f"codesign --sign - failed on {object_file_path} (rc={result.returncode}): "
            f"{result.stderr.strip()}"
        )


def fix_rpath(target, root):
    for file in get_object_files(target):
        logging.info(f"Fixing rpaths for {file}")

        # Skipping numpy because there are some dylib in .dylibs in number folder that
        # become invalid due to our rpath fixing logic.
        # IMPORTANT:
        #    Numpy was the only issue found, but it could happend again if new dependencies are added.
        is_numpy = file._str.find("numpy")
        if is_numpy > -1:
            logging.info(f"Skipping {file} because numpy")
            return

        # Guard against read-only inputs (Homebrew-provided dylibs, or
        # Qt5/framework files copied through CMake's USE_SOURCE_PERMISSIONS
        # that preserve the source's 0o444 mode). install_name_tool and
        # codesign would otherwise fail with "Permission denied".
        ensure_writable(file)

        # Prevent delete the same rpath multiple time (e.g. MacOS fat binary).
        deletedRPATH = []
        for rpath in get_rpaths(file):
            output = f"\trpath: {rpath}"

            if rpath.startswith("@") is False and rpath.startswith(".") is False and rpath not in deletedRPATH:
                delete_rpath(file, rpath)
                deletedRPATH.append(rpath)
                output += " (Deleted)"

            logging.info(output)

        logging.info(f"Fixing shared library paths for {file}")

        for library_path in get_shared_library_paths(file):
            output = f"\tlibrary path: {library_path}"

            shared_library_name = os.path.basename(library_path)
            if library_path.startswith(root) or library_path == shared_library_name:
                new_library_path = change_shared_library_path(file, library_path)
                output += f" (Changed to {new_library_path})"

            logging.info(output)

        # If this Mach-O lives inside an .app bundle, sweep up any
        # Homebrew-provided dylibs it references. We copy them into
        # Contents/lib and rewrite the load commands to @rpath so the
        # installed app is self-contained on machines without Homebrew.
        # This is the sole safeguard against "runs on my Mac / missing
        # library on somebody else's Mac" for dependencies leaking in
        # through OCIO / OIIO / OpenEXR / Python extension modules.
        bundle_lib_dir = find_bundle_lib_dir(file)
        if bundle_lib_dir is not None:
            bundle_homebrew_deps_transitively(file, bundle_lib_dir)

        # install_name_tool has just mutated one or more load commands in
        # this Mach-O, invalidating any pre-existing code signature. On
        # Apple Silicon dyld/AMFI will SIGKILL the process at load time
        # ("CODESIGNING Invalid Page") if we leave it in that state, so
        # ad-hoc re-sign the file before moving on. See codesign_adhoc().
        codesign_adhoc(file)


def read_paths_from_file(file_path):
    paths = []
    with open(file_path, "r") as file:
        for line in file:
            paths.append(line.strip())  # strip() removes newline characters
    return paths


def fix_rpath_with_lock(path, root_dir):
    with future_lock:
        return fix_rpath(str(path), str(root_dir))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    parser.add_argument("--file", type=pathlib.Path, dest="file", help="Target to sanitize")
    parser.add_argument("--files-list", type=pathlib.Path, dest="files_list", help="Files to sanitize")
    parser.add_argument("--root", type=pathlib.Path, dest="root_dir", help="Root directory", required=True)

    args = parser.parse_args()

    if args.file is None and args.files_list is None:
        parser.error("At least one of --file or --files-list is required.")

    if args.file and args.file.exists() is False:
        raise FileNotFoundError(f"Unable to locate {args.file.absolute()}")
    elif args.files_list and args.files_list.exists() is False:
        raise FileNotFoundError(f"Unable to locate {args.files_list.absolute()}")
    if args.root_dir.exists() is False:
        raise FileNotFoundError(f"Unable to locate {args.root_dir.absolute()}")

    # file option has priority over files-list.
    if args.file:
        # Fail if file is not in root
        if args.file.resolve().relative_to(args.root_dir.resolve()) is False:
            raise ValueError(f"File {args.file.absolute()} is not in root {args.root_dir.absolute()}")
    elif args.files_list:
        paths = read_paths_from_file(str(args.files_list.resolve().absolute()))
        with concurrent.futures.ThreadPoolExecutor() as executor:
            # Create a list of futures for each path to be processed.
            futures = [
                executor.submit(fix_rpath_with_lock, pathlib.Path(path), args.root_dir.resolve().absolute())
                for path in paths
            ]
            for future in concurrent.futures.as_completed(futures):
                try:
                    result = future.result()
                except Exception as e:
                    logging.error(f"Error processing path: {result}, Error: {e}")
                    raise e
