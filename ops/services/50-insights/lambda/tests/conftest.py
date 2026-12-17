"""
shared setup for the insights lambda tests. run from ops/services/50-insights:

    python3 -m pytest lambda/tests

both lambdas are called lambda_function.py, so they get loaded by path under
different names instead of through sys.path
"""
import importlib.util
import os
import sys
import types

import pytest

HERE = os.path.dirname(__file__)
WEEKLY_DIR = os.path.abspath(os.path.join(HERE, "..", "weekly_tables"))
PROCESSOR_DIR = os.path.abspath(os.path.join(HERE, "..", "firehose_processor"))

# boto3 is only touched at call time in the code under test, so a stub is
# enough when it isn't installed locally
try:
    import boto3  # noqa: F401
except ImportError:
    sys.modules["boto3"] = types.ModuleType("boto3")

# weekly lambda does "from utils.utils import ..."
sys.path.insert(0, WEEKLY_DIR)


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def weekly():
    return _load("weekly_lambda", os.path.join(WEEKLY_DIR, "lambda_function.py"))


@pytest.fixture(scope="session")
def utils():
    import utils.utils as u

    return u


@pytest.fixture(scope="session")
def processor():
    return _load("processor_lambda", os.path.join(PROCESSOR_DIR, "lambda_function.py"))
