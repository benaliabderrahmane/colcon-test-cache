# Copyright 2026 Abderahmane Benali
# Licensed under the Apache License, Version 2.0

from argparse import ArgumentParser
from contextlib import suppress
import time

from colcon_core.argument_parser.destination_collector \
    import DestinationCollectorDecorator
from colcon_core.argument_type import get_cwd_path_resolver
from colcon_core.event.job import JobEnded
from colcon_core.event.job import JobQueued
from colcon_core.event.test import TestFailure
from colcon_core.event_handler import EventHandlerExtensionPoint
from colcon_core.event_reactor import EventReactorShutdown
from colcon_core.package_selection import logger
from colcon_core.package_selection import PackageSelectionExtensionPoint
from colcon_core.plugin_system import satisfies_version
from colcon_core.subprocess import SIGINT_RESULT
from colcon_core.task import add_task_arguments
from colcon_core.verb.test import TestPackageArguments
from colcon_test_cache.cache import get_cache_path
from colcon_test_cache.cache import is_built_since
from colcon_test_cache.cache import PackageDigests
from colcon_test_cache.cache import restore_results
from colcon_test_cache.cache import store_results


class CachedPackageSelection(
    PackageSelectionExtensionPoint, EventHandlerExtensionPoint,
):
    """
    Skip packages with cached test results and cache new test results.

    The extension handles events of the following types:
    - :py:class:`colcon_core.event.job.JobEnded`
    - :py:class:`colcon_core.event.job.JobQueued`
    - :py:class:`colcon_core.event.test.TestFailure`
    - :py:class:`colcon_core.event_reactor.EventReactorShutdown`
    """

    # the priority should be lower than other extensions in order to only
    # consider selected packages and to output the result after the summary
    PRIORITY = 10

    def __init__(self):  # noqa: D107
        super().__init__()
        satisfies_version(
            PackageSelectionExtensionPoint.EXTENSION_POINT_VERSION, '^1.0')
        satisfies_version(
            EventHandlerExtensionPoint.EXTENSION_POINT_VERSION, '^1.0')
        self._start_time = None
        self._decorators = []
        self._package_args = {}
        self._digests = {}
        self._cached = set()
        self._unfinished = set()
        self._failed = set()

    def add_arguments(self, *, parser):  # noqa: D102
        parser.add_argument(
            '--test-cache-base',
            type=get_cwd_path_resolver(),
            help='The base path for cached test results. Skip packages which '
                 'have passed their tests before with the same content, '
                 'dependencies, arguments and environment variables, and '
                 'restore their test results')
        parser.add_argument(
            '--test-cache-env', nargs='*', metavar='PATTERN',
            help='Patterns of additional environment variables which affect '
                 'the tests')
        parser.add_argument(
            '--test-cache-ignore', nargs='*', metavar='PKG_NAME',
            help='Neither use nor update the cached test results of a set of '
                 'packages')
        parser.add_argument(
            '--test-cache-refresh', action='store_true',
            help='Update the cached test results without skipping any '
                 'packages')

    def check_parameters(self, args, pkg_names):  # noqa: D102
        for name in (args.test_cache_ignore or []):
            if name not in pkg_names:
                logger.warning(
                    "ignoring unknown package '{name}' in "
                    '--test-cache-ignore'.format_map(locals()))

    def select_packages(self, args, decorators):  # noqa: D102
        if not args.test_cache_base:
            return

        if not hasattr(args, 'test_result_base'):
            logger.warning(
                "Ignoring '--test-cache-base' since the invoked verb doesn't "
                "have a '--test-result-base' argument and therefore doesn't "
                'test packages')
            return

        self._start_time = time.time()
        self._decorators = decorators
        destinations = self._get_task_argument_destinations()
        package_digests = self._create_package_digests(args)
        for decorator in decorators:
            # skip packages which have already been ruled out
            if not decorator.selected:
                continue

            pkg = decorator.descriptor
            if pkg.name in (args.test_cache_ignore or []):
                continue

            package_args = TestPackageArguments(
                pkg, args, additional_destinations=destinations)
            try:
                digests = package_digests.get_digests(decorator, package_args)
            except OSError as e:  # noqa: F841
                logger.warning(
                    "Not caching the test results of package '{pkg.name}': "
                    '{e}'.format_map(locals()))
                continue
            self._package_args[pkg.name] = package_args
            self._digests[pkg.name] = digests

            if not args.test_cache_refresh and restore_results(
                get_cache_path(args.test_cache_base, pkg.name, digests),
                self._get_base_paths(pkg.name)
            ):
                logger.info(
                    "Skipping package '{pkg.name}' with cached test results "
                    "in '{pkg.path}'".format_map(locals()))
                decorator.selected = False
                self._cached.add(pkg.name)

    def __call__(self, event):  # noqa: D102
        data = event[0]

        if isinstance(data, JobQueued):
            job = event[1]
            self._unfinished.add(job)

        elif isinstance(data, TestFailure):
            job = event[1]
            self._failed.add(job)

        elif isinstance(data, JobEnded):
            job = event[1]
            if data.rc and data.rc != SIGINT_RESULT:
                self._failed.add(job)
            elif not data.rc:
                self._unfinished.discard(job)

        elif isinstance(data, EventReactorShutdown):
            if self._digests:
                self._update_cache()
            if self._cached:
                count = len(self._cached)
                suffix = 's' if count != 1 else ''
                names = ' '.join(sorted(self._cached))
                print(
                    '  {count} package{suffix} had cached test results: '
                    '{names}'.format_map(locals()))

    def _update_cache(self):
        args = self.context.args
        failed = {j.task_context.pkg.name for j in self._failed}
        unfinished = {j.task_context.pkg.name for j in self._unfinished}
        package_digests = self._create_package_digests(args)
        for decorator in self._decorators:
            name = decorator.descriptor.name
            if not decorator.selected or name not in self._digests:
                continue

            digests = self._digests[name]
            path = get_cache_path(args.test_cache_base, name, digests)
            try:
                if name in failed:
                    # independent of the files written by previous tests
                    for path in list(path.parent.glob(digests[1] + '-*')):
                        with suppress(FileNotFoundError):
                            path.unlink()
                    continue
                if name in unfinished:
                    continue

                new_digests = package_digests.get_digests(
                    decorator, self._package_args[name])
                if new_digests[1] != digests[1] or is_built_since(
                    self._package_args[name].build_base, self._start_time
                ):
                    logger.info(
                        "Not caching the test results of package '{name}' "
                        'since it has been modified while testing'
                        .format_map(locals()))
                    continue

                # the tests might have written files into the build directory
                # which must not prevent using the results the next time
                for path in {
                    path, get_cache_path(
                        args.test_cache_base, name, new_digests),
                }:
                    store_results(
                        path, self._get_base_paths(name), self._start_time)
            except OSError as e:  # noqa: F841
                logger.warning(
                    "Failed to cache the test results of package '{name}': "
                    '{e}'.format_map(locals()))

    def _create_package_digests(self, args):
        return PackageDigests(
            args, [d.descriptor.name for d in self._decorators])

    def _get_task_argument_destinations(self):
        parser = DestinationCollectorDecorator(ArgumentParser())
        add_task_arguments(parser, 'colcon_core.task.test')
        return [
            *parser.get_destinations().values(),
            'retest_until_fail', 'retest_until_pass']

    def _get_base_paths(self, name):
        package_args = self._package_args[name]
        return {
            base: getattr(package_args, base)
            for base in ('build_base', 'test_result_base')
            if getattr(package_args, base)}
