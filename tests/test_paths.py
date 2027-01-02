import pytest

from npd.paths import MAX_APP_NAME, app_name_error, build_user


@pytest.mark.parametrize("name", ["garden", "pub-signs", "2048", "a" * MAX_APP_NAME])
def test_an_ordinary_name_is_fine(name):
    assert app_name_error(name) is None


@pytest.mark.parametrize(
    "name", ["", "Garden", "a_b", "-a", "a.b", "a/b", "..", "a b", "garden\n", "gärden", "%i"]
)
def test_a_name_that_could_not_be_a_linux_user_is_refused(name):
    assert app_name_error(name)


def test_the_longest_name_still_fits_in_a_linux_user_name():
    assert len(build_user("a" * MAX_APP_NAME)) == 32
    assert "27" in app_name_error("a" * (MAX_APP_NAME + 1))
