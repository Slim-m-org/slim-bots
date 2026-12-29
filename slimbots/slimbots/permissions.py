"""The Permissions bitmask, mirroring crates/slimm-server/src/permissions.rs."""


class Permissions:
    """Named bits of the deployment-level permission bitmask; values must match the server's exactly."""

    NONE = 0
    ADMINISTRATOR = 1 << 0
    VIEW_CHANNEL = 1 << 1
    SEND_MESSAGES = 1 << 2
    MANAGE_MESSAGES = 1 << 3
    MANAGE_CHANNELS = 1 << 4
    MANAGE_ROLES = 1 << 5
    KICK_MEMBERS = 1 << 6
    BAN_MEMBERS = 1 << 7
    CREATE_INVITE = 1 << 8
    ADD_REACTIONS = 1 << 9
    ATTACH_FILES = 1 << 10
    CONNECT = 1 << 11
    SPEAK = 1 << 12
    USE_CANVAS = 1 << 13
    MANAGE_CANVAS = 1 << 14
    MANAGE_SERVER = 1 << 15
    MENTION_EVERYONE = 1 << 16
    RUN_CODE = 1 << 17
    VIEW_MODERATION_HISTORY = 1 << 18
    MOVE_MEMBERS = 1 << 19
    VIEW_TRANSCRIPTS = 1 << 20
    USE_SOUNDBOARD = 1 << 21
    CHANGE_NICKNAME = 1 << 22
    READ_DEBUG_LOGS = 1 << 23

    @classmethod
    def contains(cls, bits: int, permission: int) -> bool:
        """Whether `bits` grants `permission`, with ADMINISTRATOR bypassing all; a zero requirement is never granted."""
        if permission == cls.NONE:
            return False
        if bits & cls.ADMINISTRATOR:
            return True
        return (bits & permission) == permission

    @classmethod
    def is_one_known_bit(cls, value: int) -> bool:
        """Whether `value` is exactly one of the named bits, the rule the server applies to a UI entry's permission."""
        return any(value == bit for name, bit in vars(cls).items() if name.isupper() and name != "NONE" and isinstance(bit, int))

    @classmethod
    def names(cls, bits: int) -> list[str]:
        """Sorted names of every bit set in `bits` - for a "you're missing X" reply, never a route."""
        return sorted(
            name for name, value in vars(cls).items()
            if name.isupper() and name != "NONE" and isinstance(value, int) and bits & value
        )
