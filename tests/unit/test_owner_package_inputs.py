"""The number of unrelated packages must not multiply each import step."""

from multi_agent.cli.owner_pytest_inputs import python_inputs


class Packages(set[str]):
    scanned = 0

    def __iter__(self):
        for path in super().__iter__():
            self.scanned += 1
            yield path


def test_lookup_is_bounded_by_imports():
    packages = Packages(f"other/p{i}/__init__.py" for i in range(256))
    package = "tests/helpers/__init__.py"
    packages.update({"tests/__init__.py", package})
    modules = {
        "tests/test_sample.py": b"from .helpers import triple\ndef test_value(): assert triple(3) == 9\n"
    }
    result = python_inputs(modules, packages=packages, consumed_exports=frozenset())
    assert result == python_inputs(
        modules, packages={"tests/__init__.py", package}, consumed_exports=frozenset()
    )
    assert package in result.dependencies & result.called
    assert (package, "triple") in result.automatic
    assert packages.scanned < len(packages)
