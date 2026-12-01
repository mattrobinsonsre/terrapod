"""The identity host and the account a login resolves to."""

import pytest

from terrapod.services.vcs_provider import VCSAccount, identity_host


class _Conn:
    def __init__(self, provider: str, server_url: str = "") -> None:
        self.provider = provider
        self.server_url = server_url


@pytest.mark.parametrize(
    ("provider", "server_url", "expected"),
    [
        ("github", "", "github.com"),
        ("github", "https://api.github.com", "github.com"),
        ("github", "https://api.github.com/", "github.com"),
        ("github", "https://GitHub.Example.com/api/v3", "github.example.com"),
        ("github", "https://github.example.com/api/v3/", "github.example.com"),
        ("github", "https://github.example.com:443/api/v3", "github.example.com"),
        ("github", "https://github.example.com:8443/api/v3", "github.example.com:8443"),
        ("github", "github.example.com", "github.example.com"),
        ("gitlab", "", "gitlab.com"),
        ("gitlab", "https://gitlab.com", "gitlab.com"),
        ("gitlab", "https://gitlab.example.com/", "gitlab.example.com"),
        ("gitlab", "http://gitlab.example.com:80", "gitlab.example.com"),
        ("gitlab", "http://gitlab.example.com:8080/", "gitlab.example.com:8080"),
        ("gitlab", "  https://GITLAB.example.com  ", "gitlab.example.com"),
        ("bitbucket", "", ""),
        ("gitlab", "https://gitlab.example.com:notaport", ""),
    ],
)
def test_identity_host_spells_one_host_one_way(provider, server_url, expected):
    assert identity_host(_Conn(provider, server_url)) == expected


def test_only_a_user_account_is_a_person():
    def account(kind: str) -> VCSAccount:
        return VCSAccount(id="1", login="x", name="", kind=kind, avatar_url="")

    assert account("user").is_person
    assert not account("bot").is_person
    assert not account("organization").is_person


async def test_lookup_account_routes_by_provider():
    from unittest.mock import AsyncMock, patch

    from terrapod.services import vcs_provider

    found = VCSAccount(id="7", login="alice", name="", kind="user", avatar_url="")
    with (
        patch("terrapod.services.github_service.lookup_user", new=AsyncMock(return_value=found)),
        patch(
            "terrapod.services.gitlab_service.get_user_by_username",
            new=AsyncMock(return_value=None),
        ),
    ):
        assert await vcs_provider.lookup_account(_Conn("github"), "alice") is found
        assert await vcs_provider.lookup_account(_Conn("gitlab"), "alice") is None
        assert await vcs_provider.lookup_account(_Conn("bitbucket"), "alice") is None
