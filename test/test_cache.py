# Copyright 2026 Abderahmane Benali
# Licensed under the Apache License, Version 2.0

import os
import sys
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch
from zipfile import ZipFile

from colcon_core.event.job import JobEnded
from colcon_core.event.job import JobQueued
from colcon_core.event.test import TestFailure as _TestFailure
from colcon_core.event_reactor import EventReactorShutdown
from colcon_core.location import set_default_log_path
from colcon_core.package_decorator import add_recursive_dependencies
from colcon_core.package_decorator import get_decorators
from colcon_core.package_descriptor import PackageDescriptor
from colcon_core.subprocess import SIGINT_RESULT
from colcon_test_cache.cache import restore_results
from colcon_test_cache.cache import store_results
from colcon_test_cache.package_selection.cache import CachedPackageSelection
from colcon_test_result.test_result import get_test_results
import pytest

# each package depends on the previous one
PACKAGES = ('base', 'mid', 'leaf')

PASSED = '<testsuite name="{}" tests="3" failures="0"/>'
FAILED = '<testsuite name="{}" tests="3" failures="1"/>'


class Workspace:
    """A workspace which has been built before."""

    def __init__(self, path):
        self.path = path
        self.result_content = PASSED
        self.result_path = 'build/{}/result.xml'
        self.args = SimpleNamespace(
            build_base=str(path / 'build'),
            install_base=str(path / 'install'),
            merge_install=False,
            test_result_base=None,
            test_cache_base=str(path / 'cache'),
            test_cache_env=None,
            test_cache_ignore=None,
            test_cache_refresh=False,
            pytest_args=None,
            retest_until_fail=0,
            retest_until_pass=0)
        self.metadata = {}
        for name in PACKAGES:
            self.write('src/{}/code.py'.format(name))
            self.write('build/{}/test_{}'.format(name, name))
            self.write('install/{}/lib/{}'.format(name, name))
            self.write(
                'install/{}/share/colcon-core/packages/{}'.format(name, name))
        self.write('install/.colcon_install_layout', 'isolated')

    def write(self, path, content='content'):
        path = self.path / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def get_decorators(self, names=PACKAGES):
        descriptors = []
        for name in names:
            desc = PackageDescriptor(self.path / 'src' / name)
            desc.name = name
            desc.type = 'python'
            desc.metadata.update(self.metadata.get(name, {}))
            index = PACKAGES.index(name)
            for category in ('build', 'run'):
                desc.dependencies[category] |= \
                    set(PACKAGES[max(index - 1, 0):index])
            descriptors.append(desc)
        decorators = get_decorators(descriptors)
        add_recursive_dependencies(
            decorators, recursive_categories=('run', ))
        return decorators

    def test(self, *, names=PACKAGES, rc=0, events=(), callback=None):
        """
        Invoke the extension the same way as `colcon test` does.

        :returns: The names of the packages which have been tested
        """
        extension = CachedPackageSelection()
        extension.context = SimpleNamespace(args=self.args)
        decorators = self.get_decorators(names)
        extension.select_packages(args=self.args, decorators=decorators)

        jobs = [
            Mock(task_context=SimpleNamespace(pkg=d.descriptor))
            for d in decorators if d.selected]
        for job in jobs:
            extension((JobQueued(job), job))
        for job in jobs:
            name = job.task_context.pkg.name
            if self.result_path:
                self.write(
                    self.result_path.format(name),
                    self.result_content.format(name))
            if callback:
                callback(name)
            for event in events:
                extension((event(name), job))
            if rc is not None:
                extension((JobEnded(name, rc), job))
        extension((EventReactorShutdown(), None))
        return [job.task_context.pkg.name for job in jobs]


@pytest.fixture
def workspace(tmp_path):
    set_default_log_path(
        base_path=str(tmp_path / 'src' / 'base' / 'log'), subdirectory='test')
    # the environment of the invoking shell must not affect the tests
    with patch.dict('os.environ', clear=True):
        yield Workspace(tmp_path)
    set_default_log_path(base_path=None)


def test_skip_and_restore(workspace, capsys):
    assert workspace.test() == ['base', 'mid', 'leaf']
    assert 'cached' not in capsys.readouterr().out

    for name in PACKAGES:
        (workspace.path / 'build' / name / 'result.xml').unlink()
    assert workspace.test() == []
    assert '  3 packages had cached test results: base leaf mid\n' in \
        capsys.readouterr().out

    results = get_test_results(
        workspace.args.build_base, collect_details=False)
    assert sum(r.test_count for r in results) == 9

    # the restored result files don't affect the next invocation
    assert workspace.test() == []


def test_other_workspace_state(workspace):
    assert workspace.test() == ['base', 'mid', 'leaf']
    workspace.write('build/base/test_base', 'changed')
    workspace.write('build/base/result.xml', FAILED)
    assert workspace.test() == ['base']
    workspace.write('build/base/test_base')
    assert workspace.test() == []


@pytest.mark.parametrize('kwargs', (
    {'rc': 1},
    {'rc': SIGINT_RESULT},
    {'rc': None},
    {'events': [_TestFailure]},
))
def test_unsuccessful(workspace, kwargs):
    assert workspace.test(**kwargs) == ['base', 'mid', 'leaf']
    assert not (workspace.path / 'cache').exists()
    assert workspace.test() == ['base', 'mid', 'leaf']


def test_results(workspace):
    # the task didn't report the failure
    workspace.result_content = FAILED
    workspace.test()
    assert not (workspace.path / 'cache').exists()

    # the results are from a previous invocation
    workspace.result_path = None
    workspace.write('build/base/result.xml', PASSED)
    with patch('colcon_test_cache.package_selection.cache.time') as time:
        time.time.return_value = 2 ** 40
        workspace.test()
    assert not (workspace.path / 'cache').exists()


@pytest.mark.parametrize('path, expected', (
    ('src/base/code.py', ['base']),
    ('src/base/new.py', ['base']),
    ('src/leaf/code.py', ['leaf']),
    ('build/mid/test_mid', ['mid']),
    ('build/mid/Testing/test_mid', ['mid']),
    ('install/leaf/lib/leaf', ['leaf']),
    ('install/mid/lib/mid', ['mid', 'leaf']),
    ('install/base/lib/base', ['base', 'mid', 'leaf']),
    ('install/base/lib/new', ['base', 'mid', 'leaf']),
    # neither reproducible nor relevant for the tests
    ('install/base/lib/__pycache__/base.cpython-312.pyc', []),
    ('src/base/.git/index', []),
    ('build/base/CMakeFiles/base.dir/base.o', []),
    ('build/base/Testing/20260101-0000/Test.xml', []),
    ('build/base/Testing/Temporary/LastTest.log', []),
    ('build/base/colcon_command_prefix_build.sh.env', []),
    ('build/base/rosidl_generator_c/base/msg/plan__description.c', []),
    ('install/base/include/base/msg/plan__type_support.c', []),
    ('install/base/include/base/msg/plan__type_support.h',
     ['base', 'mid', 'leaf']),
))
def test_changed_file(workspace, path, expected):
    workspace.test()
    workspace.write(path, 'changed')
    assert workspace.test() == expected


@pytest.mark.skipif(sys.platform == 'win32', reason='Modes not supported.')
def test_changed_file_mode(workspace):
    workspace.test()
    (workspace.path / 'build' / 'leaf' / 'test_leaf').chmod(0o755)
    assert workspace.test() == ['leaf']


def test_removed_file(workspace):
    workspace.test()
    (workspace.path / 'install' / 'mid' / 'lib' / 'mid').unlink()
    assert workspace.test() == ['mid', 'leaf']


def test_changed_arguments(workspace):
    workspace.test()
    workspace.args.pytest_args = ['-k', 'name']
    assert workspace.test() == ['base', 'mid', 'leaf']
    workspace.args.pytest_args = None
    workspace.args.retest_until_fail = 2
    assert workspace.test() == ['base', 'mid', 'leaf']
    workspace.args.retest_until_fail = 0
    workspace.metadata['mid'] = {'pytest_args': ['-k', 'other']}
    assert workspace.test() == ['mid']
    workspace.metadata.clear()
    assert workspace.test() == []


def test_changed_environment(workspace):
    workspace.args.test_cache_env = ['CUSTOM_*']
    with patch.dict('os.environ', {'CUSTOM_MODE': '1', 'OTHER': '1'}):
        workspace.test()
    with patch.dict('os.environ', {'CUSTOM_MODE': '1', 'OTHER': '2'}):
        assert workspace.test() == []
    with patch.dict('os.environ', {'CUSTOM_MODE': '2', 'OTHER': '1'}):
        assert workspace.test() == ['base', 'mid', 'leaf']


@pytest.mark.parametrize('name', (
    'ASAN_OPTIONS', 'GTEST_FILTER', 'LD_PRELOAD', 'PATH', 'PYTEST_ADDOPTS',
    'PYTHONOPTIMIZE', 'RMW_IMPLEMENTATION', 'ROS_DOMAIN_ID'))
def test_default_environment(workspace, name):
    workspace.test()
    with patch.dict('os.environ', {name: 'value'}):
        assert workspace.test() == ['base', 'mid', 'leaf']


def test_additional_pattern(workspace):
    # the result might depend on a variable which wasn't considered before
    with patch.dict('os.environ', {'CUSTOM_MODE': '1'}):
        workspace.test()
    workspace.args.test_cache_env = ['CUSTOM_*']
    assert workspace.test() == ['base', 'mid', 'leaf']


@pytest.mark.parametrize('name', (
    'CMAKE_PREFIX_PATH', 'LD_LIBRARY_PATH', 'PYTHONPATH'))
def test_search_path(workspace, name):
    workspace.write('underlay/lib/module.py')
    workspace.write('archive.egg')
    paths = ('missing', 'underlay/lib', 'underlay', 'archive.egg')
    value = os.pathsep.join(
        [str(workspace.path / path) for path in paths] + [''])
    with patch.dict('os.environ', {name: value}):
        workspace.test()
        assert workspace.test() == []
        for path in ('underlay/lib/module.py', 'missing/new', 'archive.egg'):
            workspace.write(path, 'changed')
            assert workspace.test() == ['base', 'mid', 'leaf']


def test_sourced_workspace(workspace):
    value = os.pathsep.join(
        str(workspace.path / 'install' / name) for name in PACKAGES)
    with patch.dict('os.environ', {'CMAKE_PREFIX_PATH': value}):
        workspace.test()
        assert workspace.test() == []
        # available to all packages without being a dependency
        workspace.write('install/leaf/lib/leaf', 'changed')
        assert workspace.test() == ['base', 'mid', 'leaf']


def test_search_path_contains_workspace(workspace):
    value = os.pathsep.join(
        [str(workspace.path), str(workspace.path / 'install' / 'leaf')])
    with patch.dict('os.environ', {'PYTHONPATH': value}):
        workspace.test()
        assert workspace.test() == []
        workspace.write('install/leaf/lib/leaf', 'changed')
        assert workspace.test() == ['base', 'mid', 'leaf']


def test_sourced_symlink_install(workspace):
    value = os.pathsep.join(
        str(workspace.path / 'build' / name) for name in PACKAGES)
    with patch.dict('os.environ', {'PYTHONPATH': value}):
        workspace.test()
        # the test results in these directories are not relevant
        workspace.write('build/base/result.xml', FAILED)
        assert workspace.test() == []
        workspace.write('build/leaf/module.py', 'changed')
        assert workspace.test() == ['base', 'mid', 'leaf']


@pytest.mark.parametrize('path', ('conftest.py', 'src/pytest.ini'))
def test_pytest_files_in_parent_directory(workspace, path):
    workspace.test()
    workspace.write(path)
    assert workspace.test() == ['base', 'mid', 'leaf']


def test_merged_install(workspace):
    workspace.args.merge_install = True
    workspace.write('install/.colcon_install_layout', 'merged')
    workspace.test()
    assert workspace.test() == []
    workspace.write('install/lib/base', 'changed')
    assert workspace.test() == ['base', 'mid', 'leaf']


@pytest.mark.skipif(sys.platform == 'win32', reason='Symlinks not supported.')
def test_symlink_install(workspace):
    base = workspace.path / 'build' / 'base'
    workspace.write('src/base/setup.py')
    workspace.write('src/base/base/module.py')
    (base / 'setup.py').symlink_to(workspace.path / 'src/base/setup.py')
    (base / 'base').symlink_to(workspace.path / 'src/base/base')
    workspace.test()
    assert workspace.test() == []
    # imported from the source space by all packages
    workspace.write('src/base/base/module.py', 'changed')
    assert workspace.test() == ['base', 'mid', 'leaf']
    # not imported by other packages
    workspace.write('src/base/code.py', 'changed')
    assert workspace.test() == ['base']


@pytest.mark.skipif(sys.platform == 'win32', reason='Symlinks not supported.')
def test_recursive_symlink(workspace):
    src = workspace.path / 'src' / 'base'
    (src / 'self').symlink_to(src)
    (src / 'broken').symlink_to(src / 'missing')
    workspace.test()
    assert workspace.test() == []
    workspace.write('src/base/missing')
    assert workspace.test() == ['base']


@pytest.mark.parametrize('path', ('build/base', 'install/base'))
def test_missing_directory(workspace, path):
    (workspace.path / path).rename(workspace.path / 'moved')
    expected = ['base'] if path.startswith('build') else list(PACKAGES)
    with patch('colcon_test_cache.package_selection.cache.logger') as logger:
        assert workspace.test() == list(PACKAGES)
        assert logger.warning.call_count == len(expected)
        assert workspace.test() == expected


def test_unknown_package(workspace):
    names = ('mid', 'leaf')
    workspace.test(names=names)
    assert workspace.test(names=names) == []
    # the package is installed but not part of the discovered packages
    workspace.write('install/base/lib/base', 'changed')
    assert workspace.test(names=names) == ['mid', 'leaf']


def test_files_written_by_tests(workspace):
    def write_output(name):
        workspace.write('build/{}/output.txt'.format(name), 'took 1s')

    workspace.test(callback=write_output)
    assert workspace.test() == []
    for name in PACKAGES:
        (workspace.path / 'build' / name / 'output.txt').unlink()
    assert workspace.test() == []


def test_changed_while_testing(workspace):
    def change_source(name):
        if name == 'base':
            workspace.write('src/base/code.py', 'changed')

    workspace.test(callback=change_source)
    assert workspace.test() == ['base']
    workspace.write('src/base/code.py')
    assert workspace.test() == ['base']


@pytest.mark.parametrize('path', ('CMakeFiles/progress', '.ninja_log'))
def test_built_while_testing(workspace, path):
    def build(name):
        if name == 'base':
            workspace.write('build/base/test_base', 'changed')
            workspace.write('build/base/' + path)

    workspace.test(callback=build)
    assert workspace.test() == ['base']


def test_base_paths_within_source(workspace):
    workspace.args.test_cache_base = str(workspace.path / 'src/base/cache')
    workspace.args.build_base = str(workspace.path / 'src/base/build')
    for name in PACKAGES:
        workspace.write('src/base/build/{}/test'.format(name))
    workspace.result_path = 'src/base/build/{}/result.xml'
    workspace.test()
    workspace.write('src/base/log/test/logger_all.log')
    assert workspace.test() == []


def test_test_result_base(workspace):
    workspace.args.test_result_base = str(workspace.path / 'results')
    workspace.result_path = 'results/{}/result.xml'
    workspace.test()
    path = workspace.path / 'results' / 'mid' / 'result.xml'
    path.unlink()
    assert workspace.test() == []
    assert path.read_text() == PASSED.format('mid')


def test_refresh(workspace):
    workspace.test()
    workspace.args.test_cache_refresh = True
    assert workspace.test() == ['base', 'mid', 'leaf']
    workspace.args.test_cache_refresh = False
    assert workspace.test() == []

    # a failure invalidates the cached results
    workspace.args.test_cache_refresh = True
    workspace.test(events=[_TestFailure])
    workspace.args.test_cache_refresh = False
    assert workspace.test() == ['base', 'mid', 'leaf']


def test_failure_after_files_written_by_tests(workspace):
    def write_output(name):
        workspace.write('build/{}/output.txt'.format(name), 'took 1s')

    workspace.test(callback=write_output)
    workspace.args.test_cache_refresh = True
    workspace.test(events=[_TestFailure])
    workspace.args.test_cache_refresh = False
    # the result from before the files have been written is invalid too
    for name in PACKAGES:
        (workspace.path / 'build' / name / 'output.txt').unlink()
    assert workspace.test() == ['base', 'mid', 'leaf']


def test_ignore(workspace):
    workspace.args.test_cache_ignore = ['mid', 'unknown']
    workspace.test()
    assert workspace.test() == ['mid']
    workspace.args.test_cache_ignore = None
    assert workspace.test() == ['mid']
    workspace.args.test_cache_ignore = ['mid', 'unknown']
    assert workspace.test() == ['mid']

    with patch('colcon_test_cache.package_selection.cache.logger') as logger:
        CachedPackageSelection().check_parameters(
            args=workspace.args, pkg_names=set(PACKAGES))
    assert logger.warning.call_count == 1
    assert "'unknown'" in logger.warning.call_args[0][0]


def test_disabled(workspace):
    workspace.args.test_cache_base = None
    assert workspace.test() == ['base', 'mid', 'leaf']
    assert workspace.test() == ['base', 'mid', 'leaf']


def test_other_verb(workspace):
    del workspace.args.test_result_base
    with patch('colcon_test_cache.package_selection.cache.logger') as logger:
        assert workspace.test() == ['base', 'mid', 'leaf']
    assert logger.warning.call_count == 1
    assert "'--test-cache-base'" in logger.warning.call_args[0][0]


@pytest.mark.parametrize('modify', (
    lambda data: b'',
    lambda data: b'invalid',
    lambda data: data[:len(data) // 2],
    lambda data: data[:45] + bytes([data[45] ^ 255]) + data[46:],
))
def test_invalid_entry(workspace, modify):
    workspace.test()
    for path in (workspace.path / 'cache').glob('*/*'):
        path.write_bytes(modify(path.read_bytes()))
    with patch('colcon_test_cache.cache.logger') as logger:
        assert workspace.test() == ['base', 'mid', 'leaf']
    assert logger.warning.call_count == 3
    assert workspace.test() == []


def create_entry(path, contents):
    with ZipFile(str(path), 'w') as archive:
        for name, content in contents.items():
            archive.writestr(name, content)


@pytest.mark.parametrize('contents', (
    {},
    {'build_base/test_base': 'content'},
    {'build_base/result.xml': PASSED, 'build_base/test_base': 'content'},
    {'build_base/result.xml': '<other/>'},
    {'build_base/result.xml': FAILED},
    {'build_base/result.xml': PASSED, 'other_base/result.xml': PASSED},
    {'result.xml': PASSED},
))
def test_entry_with_unexpected_content(tmp_path, contents):
    entry = tmp_path / 'entry.zip'
    base_path = tmp_path / 'build'
    create_entry(entry, contents)
    assert not restore_results(entry, {'build_base': str(base_path)})
    assert not base_path.exists()


def test_entry_outside_of_base_path(tmp_path):
    entry = tmp_path / 'entry.zip'
    base_path = tmp_path / 'a' / 'base'
    create_entry(entry, {'build_base/../../outside.xml': PASSED})
    restore_results(entry, {'build_base': str(base_path)})
    assert not set(tmp_path.glob('**/*.xml')) - set(base_path.glob('*'))


@pytest.mark.skipif(sys.platform == 'win32', reason='Symlinks not supported.')
def test_entry_with_symlinked_destination(tmp_path):
    entry = tmp_path / 'entry.zip'
    (tmp_path / 'src').mkdir()
    (tmp_path / 'build').mkdir()
    (tmp_path / 'build' / 'link').symlink_to(tmp_path / 'src')
    create_entry(entry, {'build_base/link/package.xml': PASSED})
    assert not restore_results(entry, {'build_base': str(tmp_path / 'build')})
    assert list((tmp_path / 'src').iterdir()) == []


@pytest.mark.skipif(
    sys.platform == 'win32', reason='Open files can not be replaced.')
def test_concurrent_access(tmp_path):
    entry = tmp_path / 'cache' / 'entry.zip'
    base_path = tmp_path / 'build'
    base_path.mkdir()
    (base_path / 'result.xml').write_text(PASSED)
    base_paths = {'build_base': str(base_path)}
    assert store_results(entry, base_paths, 0)

    restored = []

    def store():
        for _ in range(50):
            store_results(entry, base_paths, 0)

    def restore(index):
        path = tmp_path / str(index)
        for _ in range(50):
            restored.append(restore_results(entry, {'build_base': str(path)}))

    threads = [Thread(target=store) for _ in range(4)]
    threads += [Thread(target=restore, args=(i, )) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert restored == [True] * 200
    assert list(entry.parent.iterdir()) == [entry]
