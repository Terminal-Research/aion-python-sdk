from aion.core.utils.hints import format_hint


def test_each_command_goes_on_its_own_indented_line() -> None:
    assert format_hint("Apply the migrations with", "aion db migrate") == (
        "Apply the migrations with:\n\n  aion db migrate"
    )


def test_several_commands_and_a_note() -> None:
    assert format_hint("Pick one", "a", "b", note="Either works.") == (
        "Pick one:\n\n  a\n  b\n\nEither works."
    )
