from types import SimpleNamespace
from unittest import mock

import pytest

from plane.utils import state_restrictions
from plane.utils.state_restrictions import get_allowed_state_ids, is_state_allowed_for_user

# Sloupce projektu PASPORTY (UUID ověřena proti /api/workspaces/atelier-onixia/projects/.../states/)
LEAD = "dad2e6f5-b80b-4c3b-8b33-5f43bc5fa6cc"  # LEAD
ON_HOLD = "d9eb1998-12b9-4c57-98f0-9053c0a8823d"  # ON HOLD
NABIDKA = "2352ad75-7638-4364-81e7-3ac8a978ae33"  # Nabídka (poslaná nabídka na klienta)


def _user(email):
    return SimpleNamespace(email=email)


@pytest.mark.unit
class TestStateRestrictions:
    """Vlastní role: uživatel vidí jen vybrané sloupce"""

    def test_tomas_is_no_longer_restricted(self):
        # 2026-12-14: omezení zrušeno, Tomáš vidí všechny sloupce
        user = _user("tomas.slama@onixia-pasport.cz")
        assert get_allowed_state_ids(user) is None
        assert is_state_allowed_for_user(user, NABIDKA)

    def test_unrestricted_users_are_unaffected(self):
        assert get_allowed_state_ids(_user("adam.bosak@onixia.cz")) is None
        assert get_allowed_state_ids(SimpleNamespace(email=None)) is None

    def test_mechanism_still_works_for_listed_user(self):
        # mechanismus zůstává připravený: kdo je v seznamu, vidí jen své sloupce
        with mock.patch.dict(state_restrictions.RESTRICTED_STATE_USERS, {"test@firma.cz": [LEAD, ON_HOLD]}):
            user = _user("Test@Firma.cz")  # email bez ohledu na velikost písmen
            assert set(get_allowed_state_ids(user)) == {LEAD, ON_HOLD}
            assert is_state_allowed_for_user(user, ON_HOLD)
            assert not is_state_allowed_for_user(user, NABIDKA)
