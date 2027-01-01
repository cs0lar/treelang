import json

import pytest

from tests.observation_fixtures import CASES, assert_safe_record
from treelang.observability import redact

JSON_TYPES = {
    dict: "object",
    list: "array",
    str: "string",
    int: "number",
    float: "number",
    bool: "boolean",
    type(None): "null",
}
MISSING = object()


def resolve(value, pointer):
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isdecimal() and int(key) < len(value):
            value = value[int(key)]
        else:
            return MISSING
    return value


def cut_bytes(text, limit):
    return text.encode()[:limit].decode(errors="ignore")


def reference_record(case, *, hide=redact, cut=cut_bytes):
    """Smallest selector that satisfies the fixtures. It is not a runtime API."""
    record = {"tool": case.tool, "type": JSON_TYPES[type(case.output)]}
    visible = hide(case.output, allow_content=True)
    for pointer in case.selected.get(case.tool, ()):
        value = resolve(visible, pointer)
        if value is MISSING:
            field = {"type": "missing"}
        else:
            field = {"type": JSON_TYPES[type(value)]}
            if isinstance(value, str):
                field["value"] = cut(value, case.max_bytes)
                if field["value"] != value:
                    field["truncated"] = True
            elif not isinstance(value, (dict, list)):
                field["value"] = value
        record.setdefault("fields", {})[pointer] = field
    return record


def share_everything(case):
    return {"tool": case.tool, "output": case.output}


def name_unselected_fields(case):
    return {**reference_record(case), "keys": list(case.output)}


def ignore_the_tool(case):
    pointers = tuple(p for group in case.selected.values() for p in group)
    return {"fields": {p: resolve(case.output, p) for p in pointers}}


def skip_redaction(case):
    return reference_record(case, hide=lambda value, **_: value)


def cut_nothing(case):
    return reference_record(case, cut=lambda text, limit: text)


def cut_characters(case):
    return reference_record(case, cut=lambda text, limit: text[:limit])


def cut_before_redaction(case):
    record = skip_redaction(case)
    return redact(record, allow_content=True)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_reference_record_satisfies_every_fixture(case):
    assert_safe_record(case, reference_record(case))


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
def test_private_values_are_present_in_the_raw_result(case):
    raw = json.dumps(case.output, ensure_ascii=False)
    assert all(value in raw for value in case.private)


@pytest.mark.parametrize(
    ("unsafe_record", "case_name"),
    [
        (share_everything, "nested_field_next_to_private_fields"),
        (share_everything, "objects_and_arrays_share_only_their_type"),
        (name_unselected_fields, "nothing_selected"),
        (ignore_the_tool, "selection_for_another_tool"),
        (skip_redaction, "selected_credential_stays_hidden"),
        (cut_nothing, "limit_applies_to_each_text"),
        (cut_characters, "limit_counts_bytes_not_characters"),
        (cut_before_redaction, "credential_is_removed_before_the_cut"),
    ],
)
def test_fixtures_catch_unsafe_records(unsafe_record, case_name):
    case = next(case for case in CASES if case.name == case_name)
    with pytest.raises(AssertionError, match="leaked"):
        assert_safe_record(case, unsafe_record(case))
