# colcon-test-cache

An extension for [colcon](https://colcon.readthedocs.io) which skips the tests of
packages that have not changed since their tests passed.

It is made to be used together with [ccache](https://ccache.dev):

| Step | Made faster by |
| --- | --- |
| Compile | `ccache` |
| Run the tests | `colcon-test-cache` |

`ccache` only caches the compilation of single source files. With a warm
`ccache` the build is fast, but `colcon test` still runs every test again.

## Usage

    export CMAKE_C_COMPILER_LAUNCHER=ccache CMAKE_CXX_COMPILER_LAUNCHER=ccache
    colcon build
    colcon test --test-cache-base ~/test_cache

When nothing has changed, the next `colcon test --test-cache-base ~/test_cache`
skips the tests:

    Summary: 0 packages finished [1.15s]
      4 packages had cached test results: demo_app demo_base demo_planner demo_tools

The test result files of skipped packages are restored, therefore
`colcon test-result` reports the same as if the tests had been run. Failed tests
are never cached.

### Arguments

    --test-cache-base PATH          folder of the cache, nothing is skipped or
                                    stored without it
    --test-cache-env PATTERN ...    additional environment variables which
                                    affect the tests
    --test-cache-ignore PKG ...     never use the cache for these packages, e.g.
                                    because they need hardware or the network
    --test-cache-refresh            run all tests and update the cache, e.g. for
                                    a nightly job

All of them can be set in `~/.colcon/defaults.yaml`:

    test:
      test-cache-base: /var/cache/colcon_test

### On CI

Keep two folders between the jobs: the one of `ccache` (`CCACHE_DIR`) and the one
passed to `--test-cache-base`. The `build`, `install` and `log` folders can be
deleted. Both folders can be shared between machines.

* Use the same absolute path for the workspace in every job.
* Use one test cache per CI image, or put the id of the image in a variable and
  pass its name to `--test-cache-env`. Packages installed with `apt` or `pip`
  are not checked, see below.
* Run a job with `--test-cache-refresh` from time to time, e.g. every night.
* Only let trusted machines write to the folder. The entries are not signed, so
  anyone with write access can make a package look like it has passed.

## Example

[geometry2](https://github.com/ros2/geometry2) has 15 packages and 1016 tests.
Measured with ROS 2 Jazzy in a container with 8 cores. The `build`, `install` and
`log` folders were deleted before every row:

| Caches | Change since the last run | Build | Test | Packages tested |
| --- | --- | --- | --- | --- |
| none | | 66 s | 31 s | 15 |
| `ccache` only | none | 13 s | 30 s | 15 |
| both | none | 13 s | 1 s | 1 |
| both | a test in `tf2_eigen` | 17 s | 2 s | 2 |
| both | the library in `tf2` | 13 s | 24 s | 14 |
| both | a message in `tf2_msgs` | 24 s | 32 s | 12 |

One package is always tested since it has no tests and therefore no test results.

## When a package is skipped

All of this has to be the same as in a run where the tests have passed:

* the source, build and install folders of the package
* the install folders of all packages in the workspace it depends on
* everything in the folders listed in `*_PREFIX_PATH`, `PYTHONPATH` and
  `LD_LIBRARY_PATH`, e.g. `/opt/ros/jazzy`
* the arguments passed to the tests
* `PATH`, `LD_PRELOAD`, `PYTHON*`, `CTEST_*`, `GTEST_*`, `PYTEST_*`,
  `*SAN_OPTIONS`, `ROS_*`, `RMW_*` and the variables passed to `--test-cache-env`
* the configuration files which `pytest` reads from parent folders
* the Python version, the machine type and the absolute paths

A few names are ignored because they differ between two identical builds and no
test reads them, e.g. `CMakeFiles`, `__pycache__`, `.git`, and the generated C
sources of ROS messages. The library built from those sources is checked.

The content of the files is compared, not the time stamps. After changing only a
comment in a `.cpp` file, the packages using that library are still skipped, since
the binary is the same.

## Limits

Tests can be skipped by mistake when something changes which isn't checked:

* packages installed into the system, the network, devices, and files outside of
  the package
* tests which pass once but fail the second time in the same build folder
* arguments which select tests by the previous result, e.g. `--pytest-args --lf`
* empty folders

Tests run although they could be skipped when:

* the workspace is at a different path, or has been sourced before testing
* `--merge-install` is used, since it isn't known which package a file belongs to
* the build isn't reproducible, e.g. a file contains the date or the commit
* `ccache` is switched on or off, since that changes `CMakeCache.txt`
* `ROS_DOMAIN_ID` or a similar variable is different for each job
* the package has no test result files

Entries are only removed after a failure. Old files can be deleted at any time.

It has only been tested on Linux, with `ament_cmake` and `ament_python` packages.

## Difference to colcon-cache

[colcon-cache](https://github.com/ruffsl/colcon-cache) compares the state of the
sources. It needs a separate `colcon cache lock` step and keeps its record in the
`build` folder, so deleting that folder loses it. This extension compares what
has been built, needs no extra step, restores the test results and keeps them in a
folder which can be shared. It doesn't contain code from `colcon-cache`.

## Installation

    pip install git+https://github.com/benaliabderrahmane/colcon-test-cache

The extension has to be installed into the same Python environment as colcon
itself. On Ubuntu 24.04 with colcon from `apt`, pass `--break-system-packages`.

Check that it was picked up with:

    colcon extensions colcon_core.package_selection

which should list `test_cache`.

## Tests

    pip install -e '.[test]'
    python -m pytest
    python -m flake8
