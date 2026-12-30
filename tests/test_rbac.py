from types import SimpleNamespace

from bot.services.rbac import check_guild_permission, check_hierarchy, check_role_manageable


def _member(member_id: int, role_pos: int, **perms: bool):
    guild_perms = SimpleNamespace(**perms)
    return SimpleNamespace(id=member_id, top_role=role_pos, guild_permissions=guild_perms)


def test_permission_check_requires_both_actor_and_bot() -> None:
    actor_ok = _member(1, 5, manage_channels=True)
    actor_no = _member(2, 5, manage_channels=False)
    bot_ok = _member(99, 10, manage_channels=True)
    bot_no = _member(99, 10, manage_channels=False)

    assert check_guild_permission(actor_ok, bot_ok, "manage_channels").allowed
    assert not check_guild_permission(actor_no, bot_ok, "manage_channels").allowed
    assert not check_guild_permission(actor_ok, bot_no, "manage_channels").allowed


def test_hierarchy_blocks_self_bot_owner_and_higher_roles() -> None:
    owner_id = 100
    mod = _member(10, 5)
    bot = _member(99, 8)
    target_low = _member(20, 2)
    target_high = _member(21, 6)
    target_above_bot = _member(22, 9)
    owner = _member(owner_id, 1)

    assert check_hierarchy(mod, bot, target_low, owner_id).allowed
    assert not check_hierarchy(mod, bot, mod, owner_id).allowed
    assert not check_hierarchy(mod, bot, bot, owner_id).allowed
    assert not check_hierarchy(mod, bot, owner, owner_id).allowed
    assert not check_hierarchy(mod, bot, target_high, owner_id).allowed
    assert not check_hierarchy(owner, bot, target_above_bot, owner_id).allowed
    assert check_hierarchy(owner, bot, target_high, owner_id).allowed


def test_role_manageable_checks() -> None:
    owner_id = 100
    mod = _member(10, 5)
    bot = _member(99, 8)

    class FakeRole:
        def __init__(self, name: str, pos: int, managed: bool = False, default: bool = False) -> None:
            self.name = name
            self.pos = pos
            self.managed = managed
            self._default = default

        def is_default(self) -> bool:
            return self._default

        def __ge__(self, other: int) -> bool:
            return self.pos >= other

        def __le__(self, other: int) -> bool:
            return self.pos <= other

        def __gt__(self, other: int) -> bool:
            return self.pos > other

        def __lt__(self, other: int) -> bool:
            return self.pos < other

    assert check_role_manageable(mod, bot, FakeRole("Member", 2), owner_id).allowed
    assert not check_role_manageable(mod, bot, FakeRole("BotRole", 2, managed=True), owner_id).allowed
    assert not check_role_manageable(mod, bot, FakeRole("@everyone", 0, default=True), owner_id).allowed
    assert not check_role_manageable(mod, bot, FakeRole("Admin", 7), owner_id).allowed
