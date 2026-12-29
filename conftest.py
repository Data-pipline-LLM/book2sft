"""Keep the vendored ``services`` packages isolated between test modules.

The SFT worker and the review worker each ship their own copy of
``vendor/services`` and both import it as the top-level ``services`` package.
In production they run in separate containers; in a shared pytest process the
first import would otherwise leak into the other service's tests.  Activate the
vendor that belongs to each test and drop cached modules from the other copy.
"""

import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parent
SFT_VENDOR = ROOT / "services/sft-worker/src/sft_worker/vendor"
REVIEW_VENDOR = ROOT / "services/review/src/review/vendor"
VENDOR_ROOTS = (SFT_VENDOR.resolve(), REVIEW_VENDOR.resolve())


def _belongs_to(path, vendor):
    try:
        Path(path).resolve().relative_to(vendor)
    except (TypeError, ValueError):
        return False
    return True


def _top_level_python_names(vendor):
    return {
        path.name[:-3] if path.suffix == ".py" else path.name
        for path in vendor.iterdir()
        if (path.is_file() and path.suffix == ".py")
        or (path.is_dir() and (path / "__init__.py").is_file())
    }


def _activate_vendor(vendor):
    vendor = vendor.resolve()
    foreign = [root for root in VENDOR_ROOTS if root != vendor]
    shared_names = set.intersection(
        *(_top_level_python_names(root) for root in VENDOR_ROOTS)
    )

    for name, module in list(sys.modules.items()):
        file = getattr(module, "__file__", None)
        if not file or name.split(".", 1)[0] not in shared_names:
            continue
        if any(_belongs_to(file, root) for root in foreign):
            del sys.modules[name]

    for root in VENDOR_ROOTS:
        while str(root) in sys.path:
            sys.path.remove(str(root))
    sys.path.insert(0, str(vendor))

    import services

    own_services = vendor / "services"
    paths = [
        path
        for path in getattr(services, "__path__", [])
        if not any(_belongs_to(path, root) for root in foreign)
    ]
    paths = [path for path in paths if Path(path).resolve() != own_services.resolve()]
    services.__path__[:] = [str(own_services), *paths]


def _vendor_for_test(path):
    resolved = path.resolve()
    if resolved.is_relative_to(ROOT / "services/review"):
        return REVIEW_VENDOR
    if resolved.is_relative_to(ROOT / "services/sft-worker") or resolved.is_relative_to(
        ROOT / "tests"
    ):
        return SFT_VENDOR
    return None


@pytest.fixture(autouse=True)
def isolate_vendored_services(request):
    node_path = getattr(request.node, "path", None)
    if node_path is None:
        node_path = Path(str(request.node.fspath))
    vendor = _vendor_for_test(Path(node_path))
    if vendor is not None:
        _activate_vendor(vendor)
    yield
