from pathlib import Path

import pytest

HERE = Path(__file__).parent
RDFLIB_NOISE = "ignore:ConjunctiveGraph is deprecated:DeprecationWarning"


OPT_IN = ("perf", "scaling")


def pytest_collection_modifyitems(config, items):
    """Silence rdflib's deprecation noise here, and skip ``perf`` and ``scaling`` tests unless selected.

    Both start worker subprocesses, about 1.5 s each, which would otherwise run in
    every cell of the OS/Python matrix. The benchmark workflow selects them.
    """
    expression = config.getoption("-m") or ""
    for item in items:
        if not item.path.is_relative_to(HERE):
            continue
        item.add_marker(pytest.mark.filterwarnings(RDFLIB_NOISE))
        for marker in OPT_IN:
            if item.get_closest_marker(marker) and marker not in expression:
                item.add_marker(pytest.mark.skip(reason=f"slow, run with `pytest -m {marker}`"))
