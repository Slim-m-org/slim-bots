"""The whole deployment as one live, refreshable object: `bot.space`; see docs/framework.md."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .http import ApiError, is_forbidden, is_not_found
from .models import Channel, Member, Role
from .permissions import Permissions

if TYPE_CHECKING:
    from .http import AsyncClient

log = logging.getLogger(__name__)

ALL_PERMISSIONS = sum(bit for name, bit in vars(Permissions).items() if name.isupper() and isinstance(bit, int))


class Space:
    """Getters/setters over a deployment's members, channels and roles."""

    def __init__(self, client: AsyncClient) -> None:
        self._client = client
        self.members: dict[str, Member] = {}
        self.channels: dict[str, Channel] = {}
        self.roles: dict[str, Role] = {}
        self.roles_readable: bool | None = None
        self._warned_unscoped = False

    def _base_permissions(self, role_ids: list[str], *, is_owner: bool = False) -> int:
        """The member's bits from the role table; the Space owner holds every bit whatever their roles, as the server rules."""
        if is_owner:
            return ALL_PERMISSIONS
        bits = 0
        for role in self.roles.values():
            if role.is_everyone or role.id in role_ids:
                bits |= role.permissions
        return bits

    def _member_permissions(self, member: Member, role_ids: list[str]) -> int:
        return self._base_permissions(role_ids, is_owner=member.is_owner)

    def _top_role_position(self, role_ids: list[str]) -> tuple[bool, int | None]:
        """`(known, position)` of the highest held role in `.roles`; unknown when a held role or its position is missing."""
        held = [r for r in role_ids if not (r in self.roles and self.roles[r].is_everyone)]
        positions = [self.roles[r].position if r in self.roles else None for r in held]
        if not self.roles_readable or None in positions:
            return False, None
        return True, max((p for p in positions if p is not None), default=None)

    def _rerank(self, member: Member) -> None:
        known, position = self._top_role_position(member.role_ids)
        if known:
            member._set_top_role_position(position)

    def _make_member(self, data: dict[str, Any]) -> Member:
        role_ids = data.get("role_ids") or []
        member = Member(data, base_permissions=self._base_permissions(role_ids, is_owner=bool(data.get("is_owner"))))
        if not member.rank_known:
            self._rerank(member)
        return member

    async def refresh_rank(self, member: Member) -> bool:
        """Rereads `member`'s place on the role ladder, leaving permissions alone; False when the server does not say."""
        member._read_rank(await self._client.get_user(member.id))
        if not member.rank_known:
            self._rerank(member)
        return member.rank_known

    async def ladder_reach(self, invoker: Member, target: Member) -> bool | None:
        """Whether the role ladder puts `target` strictly below `invoker`, both reread now; None when either rank is unreadable."""
        try:
            if await self.refresh_rank(invoker) and await self.refresh_rank(target):
                return invoker.outranks(target)
        except ApiError:
            pass
        return None

    async def refresh_roles(self) -> dict[str, Role]:
        """Reloads every role; needs MANAGE_ROLES, else the table is emptied, `roles_readable` goes False and the 403 is raised."""
        try:
            roles = await self._client.list_roles()
        except ApiError as err:
            if is_forbidden(err):
                self.roles_readable = False
                self.roles = {}
            raise
        self.roles_readable = True
        self.roles = {r["id"]: Role(r) for r in roles}
        return self.roles

    async def refresh_permissions(self, member: Member) -> bool:
        """Reads `member`'s effective bits from the read-only route; False when the server has no such route."""
        try:
            data = await self._client.member_permissions(member.id)
        except ApiError as err:
            # An older server has no such route, and its 404 carries no words of its own.
            if err.status == 404 and err.reason != "no such member":
                return False
            raise
        member._apply_roles(member.role_ids, int(data["permissions"]))
        return True

    async def permissions_in(self, member_id: str, channel_id: str) -> int:
        """`member_id`'s effective bits in `channel_id`, zero unless both they and the bot can view it; raises on a failed read.
        A server older than this read ignores the channel and answers deployment-wide bits, logged once."""
        data = await self._client.member_permissions(member_id, channel_id=channel_id)
        bits = int(data["permissions"])
        if "channel_id" not in data and not self._warned_unscoped:
            self._warned_unscoped = True
            log.warning("this slim-m server cannot scope permissions to a channel; checking deployment-wide bits instead")
        return bits

    async def refresh_channels(self) -> dict[str, Channel]:
        channels = await self._client.list_channels()
        self.channels = {c["id"]: Channel(c) for c in channels}
        return self.channels

    def apply_channel_frame(self, frame: dict[str, Any]) -> None:
        """Applies a `channel.created`, `channel.updated` or `channel.deleted` frame to `.channels`."""
        kind = frame.get("type")
        if kind in ("channel.created", "channel.updated"):
            channel = Channel(frame["channel"])
            self.channels[channel.id] = channel
        elif kind == "channel.deleted":
            self.channels.pop(frame["channel_id"], None)

    async def refresh_members(self, *, page_size: int = 200) -> dict[str, Member]:
        """Reloads the full member list, one call per `page_size` members."""
        members: dict[str, Member] = {}
        after = None
        while True:
            page = await self._client.list_members(after=after, limit=page_size)
            if not page:
                break
            for data in page:
                members[data["id"]] = self._make_member(data)
            after = page[-1]["id"]
            if len(page) < page_size:
                break
        self.members = members
        return self.members

    async def fetch_member(self, user_id: str) -> Member:
        """Fetches and caches one member directly, for an author not yet in `.members`."""
        data = await self._client.get_user(user_id)
        member = self._make_member(data)
        self.members[user_id] = member
        return member

    def reapply_roles(self) -> None:
        """Recomputes every cached member's permissions from the current `.roles`, after a role's bits changed."""
        for member in self.members.values():
            member._apply_roles(member.role_ids, self._member_permissions(member, member.role_ids))
            self._rerank(member)

    async def find_member(self, user_id: str) -> Member | None:
        """The cached member for `user_id`, else one fetched directly; None only when the server answers 404 for that user."""
        member = self.members.get(user_id)
        if member is not None:
            return member
        try:
            return await self.fetch_member(user_id)
        except ApiError as err:
            if is_not_found(err):
                return None
            raise

    async def get_member(self, id_or_name: str, *, usernames_only: bool = False) -> Member | None:  # NOSONAR: public awaitable API, bots await it
        """A cached member by exact id, else by username, else by a display name only one member has (names case-insensitive)."""
        member = self.members.get(id_or_name)
        if member:
            return member
        needle = id_or_name.lower()
        by_username = next((m for m in self.members.values() if m.username.lower() == needle), None)
        if by_username is not None or usernames_only:
            return by_username
        named = self.members_named(id_or_name)
        return named[0] if len(named) == 1 else None

    def members_named(self, display_name: str) -> list[Member]:
        """Every cached member whose display name is `display_name` (case-insensitive); more than one means ask for the username."""
        needle = display_name.lower()
        return [m for m in self.members.values() if m.display_name.lower() == needle]

    def channel_label(self, channel_id: str | None, fallback: str | None = None) -> str:
        """`#name` for a channel the space knows, else `fallback`, else the id itself."""
        channel = self.channels.get(channel_id) if channel_id else None
        if channel is not None:
            return f"#{channel.name}"
        return fallback if fallback is not None else (channel_id or "")

    def get_channel(self, id_or_name: str) -> Channel | None:
        channel = self.channels.get(id_or_name)
        if channel:
            return channel
        needle = id_or_name.lower()
        for channel in self.channels.values():
            if channel.name.lower() == needle:
                return channel
        return None

    async def find_channel_by_path(self, path: str) -> str | None:
        """Refreshes the channels and returns the id of `category/channel` (or a bare `channel`), by name without case; None when nothing matches."""
        category_name, _, channel_name = path.rpartition("/")
        await self.refresh_channels()
        candidates = [c for c in self.channels.values() if c.name.lower() == channel_name.lower()]
        if not category_name:
            return candidates[0].id if candidates else None
        categories = await self._client.call("GET", "/categories") or []
        wanted = {c["id"] for c in categories if c.get("name", "").lower() == category_name.lower()}
        return next((c.id for c in candidates if c.category_id in wanted), None)

    def get_role(self, id_or_name: str) -> Role | None:
        role = self.roles.get(id_or_name)
        if role:
            return role
        needle = id_or_name.lower()
        for role in self.roles.values():
            if role.name.lower() == needle:
                return role
        return None

    async def grant_role(self, member: Member, role: Role | str) -> Member:
        """Grants `role` (a `Role` or a role id) to `member`, updating the cache in place."""
        role_id = role.id if isinstance(role, Role) else role
        await self._client.assign_role(member.id, role_id)
        if role_id not in member.role_ids:
            new_role_ids = member.role_ids + [role_id]
            member._apply_roles(new_role_ids, self._member_permissions(member, new_role_ids))
            self._rerank(member)
        return member

    async def revoke_role(self, member: Member, role: Role | str) -> Member:
        """Revokes `role` from `member` and updates the cache in place."""
        role_id = role.id if isinstance(role, Role) else role
        await self._client.unassign_role(member.id, role_id)
        remaining = [r for r in member.role_ids if r != role_id]
        member._apply_roles(remaining, self._member_permissions(member, remaining))
        self._rerank(member)
        return member

    async def resolve_member(self, storage_key: str) -> Member:
        """The reverse of `Member.storage_key`: a live `Member` for a stored id."""
        member = self.members.get(storage_key)
        if member:
            return member
        return await self.fetch_member(storage_key)

    def to_dict(self) -> dict[str, dict[str, Any]]:
        """The whole space as one nested dict - for introspection, not the wire."""
        return {
            "members": {mid: vars(m).copy() for mid, m in self.members.items()},
            "channels": {cid: vars(c).copy() for cid, c in self.channels.items()},
            "roles": {rid: vars(r).copy() for rid, r in self.roles.items()},
        }
