from uuid import uuid4

import pytest

from opentaxii.auth.sqldb.models import Account
from tests.fixtures import COLLECTION_OPEN


def test_account_permissions(app):
    account = Account()

    account.permissions = {
        "taxii1-read": "read",
        "taxii1-modify": "modify",
        "taxii2-both": ["read", "write"],
        "taxii2-read": ["read"],
        "taxii2-write": ["write"],
    }
    assert account.permissions == {
        "taxii1-read": "read",
        "taxii1-modify": "modify",
        "taxii2-both": ["read", "write"],
        "taxii2-read": ["read"],
        "taxii2-write": ["write"],
    }

    with pytest.raises(
        ValueError,
        match=r"Unknown TAXII1 permission 'bad' specified for collection 'taxii1-fail'",
    ):
        account.permissions = {"taxii1-fail": "bad"}

    with pytest.raises(
        ValueError,
        match=r"Unknown TAXII2 permission '\['read', 'bad'\]' specified for collection 'taxii2-fail'",
    ):
        account.permissions = {"taxii2-fail": ["read", "bad"]}


@pytest.mark.parametrize("taxii1_enabled", [True, False])
def test_password_change_keeps_taxii2_permissions(
    server, db_collections, monkeypatch, taxii1_enabled
):
    if not taxii1_enabled:
        monkeypatch.setattr(server, "servers", server.servers._replace(taxii1=None))
    auth = server.auth
    account = auth.api.create_account("publisher", "initial")
    permissions = {
        str(db_collections[0].id): ["write"],
        str(db_collections[1].id): ["read"],
    }
    account.permissions = permissions.copy()
    auth.api.update_account(account)

    auth.update_account(account, "changed")
    token = auth.authenticate("publisher", "changed")
    assert auth.get_account(token).permissions == permissions


def test_update_account_filters_unknown_collections(server, collections, db_api_roots):
    api = server.servers.taxii2.persistence.api
    collection = api.add_collection(str(db_api_roots[-1].id), "Private")
    permissions = {COLLECTION_OPEN: "read", str(collection.id): ["write"]}
    account = server.auth.api.create_account("mixed", "initial")
    account.permissions = {**permissions, "missing": "modify", str(uuid4()): ["read"]}

    updated = server.auth.update_account(account, None)
    assert updated.permissions == permissions
