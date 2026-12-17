"""A normal module can expose a wrapper and a direct re-export."""

import pytest
import test_owner_replacement_inputs as env

repository = env.repository
history = env.history


@pytest.mark.parametrize("kind", ["reexport", "wrapper", "single", "package", "module"])
def test_control_repeats_both_delivered_functions(repository, history, kind):
    _, register, review = history
    test = "tests/test_prices.py"
    helper = "tests/discount.py"
    second = "tests/taxes.py"
    api = (
        "from tests.discount import adjust\n"
        "from tests.taxes import add_tax as gross\n"
        "def net(n): return adjust(n)\n"
    )
    if kind == "wrapper":
        api = api.replace(" as gross", "") + "def gross(n): return add_tax(n)\n"
    if kind == "single":
        api += "def for_report(n): return adjust(n)\n"
    source = (
        "from feature import net, gross\n"
        "from .oracle import expected_net, expected_gross\n"
        "def test_net(): assert net(10) == expected_net()\n"
        "def test_gross(): assert gross(10) == expected_gross()\n"
    )
    if kind == "single":
        source = source.replace(
            "def test_net(): assert net(10) == expected_net()\n", ""
        )
    if kind == "module":
        source = (
            source.replace("from feature import net, gross", "import feature")
            .replace("assert net(", "assert feature.net(")
            .replace("assert gross(", "assert feature.gross(")
        )
    first = env.commit(
        repository,
        **{
            "tests/__init__.py": "",
            ("feature/__init__.py" if kind == "package" else "feature.py"): api,
            helper: "def adjust(n): return n - 1\ndef net_target(): return 9\n",
            second: "def add_tax(n): return n + 2\ndef gross_target(): return 12\n",
            "tests/oracle.py": (
                "from .discount import net_target\n"
                "from .taxes import gross_target\n"
                "def expected_net(): return net_target()\n"
                "def expected_gross(): return gross_target()\n"
            ),
            test: source,
            "tests/test_fixed.py": "from feature import gross\ndef test_gross(): assert gross(10) == 12\n",
        },
    )
    assert register(1, "original", first, {"pytest": [test]})["status"] == "passed"
    delivered = env.commit(
        repository,
        **{
            helper: "def adjust(n): return n + (-1)\ndef net_target(): return 9\n",
            second: "def add_tax(n): return n + 3\ndef gross_target(): return 13\n",
        },
    )
    report = review(delivered)
    run = report["runs"][0]["result"]
    witness = register(2, "witness", delivered, {"pytest": ["tests/test_fixed.py"]})
    ctrl = run["input_control"]
    assert ctrl["status"] == "unverified"
    assert second in ctrl["displaced_modules"]
    assert run["delivered_inputs"]["status"] == "passed"
    assert witness["status"] == "failed"
    assert report["status"] != "passed"
