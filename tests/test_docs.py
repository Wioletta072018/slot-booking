from __future__ import annotations

import re

from tests.conftest import ROOT


def test_every_error_code_is_explained_in_readme() -> None:
    sources = [ROOT / "app/core/errors.py", ROOT / "app/api/middleware.py"]
    sources += sorted((ROOT / "app/bootstrap").glob("*.py"))
    codes = set()
    for source in sources:
        text = source.read_text()
        codes |= set(re.findall(r'code = "([a-z_]+)"', text))
        codes |= set(re.findall(r'"code": "([a-z_]+)"', text))
    assert len(codes) > 30
    readme = (ROOT / "README.md").read_text()
    table = readme.split("### Коды ошибок", 1)[1].split("\n## ", 1)[0]
    missing = sorted(code for code in codes if f"`{code}`" not in table)
    assert not missing, f"add to README, section 'Коды ошибок': {missing}"
