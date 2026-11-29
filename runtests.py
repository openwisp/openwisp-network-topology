#!/usr/bin/env python

"""Run topology tests and validate focused Django test labels."""

import os
import sys

import pytest

from openwisp_utils.test.runner import (
    InvalidTestArgument,
    compile_test_label_pattern,
    prepare_focused_django_tests,
    prepare_focused_pytest_tests,
    validate_test_labels,
)

sys.path.insert(0, "tests")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "openwisp2.settings")


def run_focused_tests(arguments):
    import django

    sample_modules = (
        "openwisp2.sample_network_topology.tests",
        "openwisp2.sample_integration_device.tests",
    )
    pattern = compile_test_label_pattern(
        module_roots=(
            "openwisp_network_topology.tests",
            "openwisp_network_topology.integrations.device.tests",
        ),
        exact_modules=sample_modules,
        allow_subpackages=True,
    )
    allowed_flags = ("--failfast", "--noinput")
    try:
        labels = prepare_focused_django_tests(
            arguments, pattern, sample_modules, allowed_flags
        )
        flags = [argument for argument in arguments if argument in allowed_flags]
        nodes = prepare_focused_pytest_tests(
            labels,
            flags,
            {
                "openwisp_network_topology.tests.test_websockets": (
                    "openwisp_network_topology/tests/test_websockets.py"
                )
            },
        )
        if nodes is not None:
            return pytest.main(nodes)
        django.setup()
        validate_test_labels(labels)
    except InvalidTestArgument as error:
        print(error, file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    from django.core.management import execute_from_command_line

    if sys.argv[1:2] == ["--focused"]:
        result = run_focused_tests(sys.argv[2:])
        if result is not None:
            sys.exit(result)
        execute_from_command_line(sys.argv)
        sys.exit(0)

    args = sys.argv
    args.insert(1, "test")
    if not os.environ.get("SAMPLE_APP", False):
        args.insert(2, "openwisp_network_topology")
        args.insert(3, "openwisp_network_topology.integrations.device")
    else:
        args.insert(2, "openwisp2")
    if os.environ.get("WIFI_MESH", False):
        args.extend(["--tag", "wifi_mesh"])
    else:
        args.extend(["--exclude-tag", "wifi_mesh"])
    execute_from_command_line(args)
    sys.exit(
        pytest.main(
            [os.path.join("openwisp_network_topology", "tests", "test_websockets.py")]
        )
    )
