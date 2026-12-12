"""Check explicit Legion requests against the models used in an inbox reply."""
import re

_CODE = re.compile(r"(?<!\w)([YR])[ -]?([79]000P?)(?![A-Z0-9])", re.I)
_YEAR = r"(20[12]\d)"


def _models(text: str) -> set[tuple[str, str]]:
    result = set()
    for match in _CODE.finditer(text):
        after = re.match(r"[\s(/-]+" + _YEAR + r"\b", text[match.end():])
        before = re.search(r"\b" + _YEAR + r"[\s(/-]+$", text[:match.start()])
        edition = after or before
        result.add(("".join(match.groups()).upper(), edition.group(1) if edition else ""))
    return result


def model_mismatch(request: str, reply: str, names: list[str]) -> bool:
    """Do not substitute another code/year. Allow questions without a product offer."""
    wanted = _models(request)
    if not wanted:
        return False
    for name in names:
        codes = _models(name)
        if not codes or not all(
            any(code == req and (not year or edition == year) for req, year in wanted)
            for code, edition in codes
        ):
            return True
    return any(
        not any(code == req and (not year or not edition or year == edition) for req, year in wanted)
        for code, edition in _models(reply)
    )
