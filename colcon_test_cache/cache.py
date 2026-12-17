# Copyright 2026 Abderahmane Benali
# Licensed under the Apache License, Version 2.0

from contextlib import suppress
from fnmatch import fnmatch
import hashlib
import os
from pathlib import Path
import platform
import shutil
import sys
from tempfile import TemporaryDirectory
import uuid
from zipfile import BadZipFile
from zipfile import ZIP_DEFLATED
from zipfile import ZipFile

from colcon_core.location import get_log_path
from colcon_core.logging import colcon_logger
from colcon_core.shell import find_installed_packages
from colcon_test_result.test_result import get_test_results

logger = colcon_logger.getChild(__name__)

"""The version of the cache, entries from other versions are ignored."""
CACHE_VERSION = 1

"""The patterns of environment variables with paths to other packages."""
SEARCH_PATH_VARIABLES = (
    '*_PREFIX_PATH', 'DYLD_LIBRARY_PATH', 'LD_LIBRARY_PATH', 'PYTHONPATH')

"""The patterns of environment variables which are always considered."""
ENVIRONMENT_VARIABLES = SEARCH_PATH_VARIABLES + (
    '*SAN_OPTIONS', 'CTEST_*', 'GTEST_*', 'LD_PRELOAD', 'PATH', 'PYTEST_*',
    'PYTHON*', 'RMW_*', 'ROS_*')

# files which are not used by tests but differ between identical builds
_ignore_names = shutil.ignore_patterns(
    '.git', '.hg', '.ninja_deps', '.ninja_log', '.pytest_cache', '.svn',
    'CMakeFiles', '__pycache__', 'colcon_command_prefix_*',
    # the order of the includes is random without ros2/rosidl#846, the library
    # which is built from these files is being considered
    '*__description.c', '*__type_support.c')

# files which pytest considers in all parent directories
_PYTEST_FILES = (
    '.pytest.ini', '.pytest.toml', 'conftest.py', 'pyproject.toml',
    'pytest.ini', 'pytest.toml', 'setup.cfg', 'tox.ini')


class PackageDigests:
    """Compute digests of everything the tests of a package depend on."""

    def __init__(self, args, package_names):
        """
        Construct a PackageDigests.

        :param args: The parsed command line arguments
        :param package_names: The names of all discovered packages
        """
        self._build_base = os.path.abspath(args.build_base)
        self._install_base = os.path.abspath(args.install_base)
        self._merge_install = args.merge_install
        self._patterns = ENVIRONMENT_VARIABLES + tuple(
            args.test_cache_env or ())
        # without a descriptor it is unknown which packages depend on these
        self._undiscovered_names = set(find_installed_packages(
            Path(self._install_base)) or ()) - set(package_names)
        # these might be located in the directory of a package
        log_path = get_log_path()
        self._ignored_paths = {
            os.path.abspath(str(path)) for path in (
                args.build_base, args.install_base, args.test_result_base,
                args.test_cache_base, log_path and log_path.parent,
            ) if path}
        self._digests = {}

    def get_digests(self, decorator, package_args):
        """
        Get the digests for a package.

        The tests commonly write files into the build directory.
        Therefore that digest is separate from all others.

        :param decorator: The package decorator
        :param package_args: The arguments to test the package
        :returns: The digest of the build directory and the digest of
          everything else
        :rtype: tuple
        :raises OSError: if a directory doesn't exist or a file can't be read
        """
        pkg = decorator.descriptor
        data = [
            CACHE_VERSION, sys.version, platform.machine(), pkg.name, pkg.type,
            sorted(package_args.__dict__.items()),
            self._patterns, _get_environment_variables(self._patterns),
            self._get_digest(package_args.path),
        ]
        for parent in Path(os.path.abspath(package_args.path)).parents:
            data += (_get_file_digest(str(parent / n)) for n in _PYTEST_FILES)
        for name in sorted(
            {pkg.name, *decorator.recursive_dependencies} |
            self._undiscovered_names
        ):
            data.append((name, self._get_digest(
                self._install_base if self._merge_install
                else os.path.join(self._install_base, name))))
            # Python packages might be used from the build directory
            build_base = os.path.join(self._build_base, name)
            if name != pkg.name and \
                    os.path.islink(os.path.join(build_base, 'setup.py')):
                data.append(self._get_build_digest(build_base))
        for path in self._get_search_paths():
            if os.path.isfile(path):
                data.append(_get_file_digest(path))
            elif os.path.dirname(path) != self._build_base:
                data.append(self._get_digest(path))
            elif path != os.path.abspath(package_args.build_base):
                data.append(self._get_build_digest(path))
        return (
            self._get_build_digest(package_args.build_base),
            hashlib.sha256(repr(data).encode()).hexdigest())

    def _get_search_paths(self):
        paths = {
            os.path.abspath(path)
            for _, value in _get_environment_variables(SEARCH_PATH_VARIABLES)
            for path in value.split(os.pathsep) if os.path.exists(path)}
        for path in sorted(paths):
            parents = {str(p) for p in Path(path).parents}
            # the content of nested directories is already being considered
            if paths.isdisjoint(parents) or \
                    not self._ignored_paths.isdisjoint({path} | parents):
                yield path

    def _get_build_digest(self, path):
        if path not in self._digests:
            testing_path = Path(path) / 'Testing'
            # the results of the previous invocation
            ignored_paths = {
                os.path.join(path, '.cmake'),
                os.path.join(path, 'colcon_test.rc'),
                str(testing_path / 'TAG'),
                str(testing_path / 'Temporary'),
                *(str(p) for p in testing_path.glob('[0-9]*-[0-9]*'))}
            get_test_results(path, collect_details=False, files=ignored_paths)
            self._digests[path] = _get_directory_digest(
                path, self._ignored_paths | ignored_paths)
        return self._digests[path]

    def _get_digest(self, path):
        if path not in self._digests:
            self._digests[path] = _get_directory_digest(
                path, self._ignored_paths)
        return self._digests[path]


def _get_environment_variables(patterns):
    return sorted(
        (name, value) for name, value in os.environ.items()
        if any(fnmatch(name, pattern) for pattern in patterns))


def _get_directory_digest(path, ignored_paths):
    digest = hashlib.sha256()
    visited = set()
    for dirpath, dirnames, filenames in os.walk(
        path, onerror=_raise, followlinks=True
    ):
        # symlinks might be recursive
        realpath = os.path.realpath(dirpath)
        if realpath in visited:
            digest.update(repr((dirpath, realpath)).encode())
            dirnames.clear()
            continue
        visited.add(realpath)

        ignored_names = _ignore_names(dirpath, dirnames + filenames)
        dirnames[:] = sorted(
            name for name in dirnames if name not in ignored_names and
            os.path.join(dirpath, name) not in ignored_paths)
        for name in sorted(filenames):
            file_path = os.path.join(dirpath, name)
            if name not in ignored_names and file_path not in ignored_paths:
                digest.update(repr((
                    os.path.relpath(file_path, path),
                    os.access(file_path, os.X_OK),
                    _get_file_digest(file_path))).encode())
    return digest.hexdigest()


def _raise(error):
    raise error


def _get_file_digest(path):
    # the content of e.g. a broken symlink or a socket isn't available
    if not os.path.isfile(path):
        return None
    digest = hashlib.sha256()
    with open(path, 'rb') as h:
        for chunk in iter(lambda: h.read(2 ** 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def is_built_since(build_base, start_time):
    """
    Check if a package is being built by make or ninja since a given time.

    :param str build_base: The build directory of the package
    :param float start_time: The time
    :rtype: bool
    """
    for name in ('CMakeFiles', '.ninja_log'):
        with suppress(FileNotFoundError):
            if os.path.getmtime(os.path.join(build_base, name)) >= start_time:
                return True
    return False


def get_cache_path(cache_base, package_name, digests):
    """
    Get the path of a cache entry.

    :param str cache_base: The base path of the cache
    :param str package_name: The package name
    :param tuple digests: The digests of the package
    :rtype: Path
    """
    return Path(cache_base) / package_name / (
        '-'.join(reversed(digests)) + '.zip')


def restore_results(path, base_paths):
    """
    Restore the test result files from a cache entry.

    :param Path path: The path of the cache entry
    :param dict base_paths: The mapping from names to the directories
      containing the result files
    :returns: True if the result files have been restored, False otherwise
    :rtype: bool
    """
    try:
        with ZipFile(str(path)) as archive, TemporaryDirectory() as temp_base:
            archive.extractall(temp_base)
            # the cache might be shared, therefore never restore other files
            files = _get_passed_files(temp_base)
            if not files or files != {
                os.path.join(dirpath, name)
                for dirpath, _, names in os.walk(temp_base) for name in names
            }:
                raise BadZipFile('It must only contain passed test results')

            destinations = {}
            for file_path in files:
                name, rel_path = os.path.relpath(
                    file_path, temp_base).split(os.sep, 1)
                base_path = os.path.realpath(base_paths[name])
                destination = os.path.join(base_path, rel_path)
                if os.path.realpath(destination) != destination:
                    raise BadZipFile(
                        "'{destination}' is a symlink".format_map(locals()))
                destinations[file_path] = destination
            for file_path, destination in destinations.items():
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                shutil.move(file_path, destination)
    except FileNotFoundError:
        return False
    except Exception as e:  # noqa: F841
        # various exceptions are raised for archives with invalid content
        logger.warning(
            "Ignoring invalid cache entry '{path}': {e}".format_map(locals()))
        return False
    return True


def _get_passed_files(base_path, start_time=0):
    files = set()
    results = get_test_results(base_path, collect_details=False, files=files)
    files = {f for f in files if os.path.getmtime(f) >= start_time}
    if any(
        r.error_count or r.failure_count for r in results if r.path in files
    ):
        return None
    return files


def store_results(path, base_paths, start_time):
    """
    Store the test result files in a cache entry.

    :param Path path: The path of the cache entry
    :param dict base_paths: The mapping from names to the directories
      containing the result files
    :param float start_time: The time when the tests have been started, older
      result files are being ignored
    :returns: True if the result files have been stored, False if there are
      either no result files or any of them contains errors or failures
    :rtype: bool
    """
    contents = {}
    for name, base_path in base_paths.items():
        files = _get_passed_files(base_path, start_time)
        if files is None:
            return False
        for file_path in files:
            rel_path = Path(os.path.relpath(file_path, base_path)).as_posix()
            contents[name + '/' + rel_path] = Path(file_path).read_bytes()
    if not contents:
        return False

    path.parent.mkdir(parents=True, exist_ok=True)
    # the same entry might be used by other invocations at the same time
    temp_path = path.with_name(uuid.uuid4().hex)
    try:
        with ZipFile(str(temp_path), 'w', ZIP_DEFLATED) as archive:
            for name in sorted(contents):
                archive.writestr(name, contents[name])
        os.replace(str(temp_path), str(path))
    finally:
        with suppress(FileNotFoundError):
            temp_path.unlink()
    return True
