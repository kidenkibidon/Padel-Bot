"""Admission is enforced before Telegram handlers can persist any player data."""

GROUP_TYPES = frozenset(("group", "supergroup"))
ADMIN_STATUSES = frozenset(("administrator", "creator"))
PRIMARY_GROUP = "padel_escape"
SECOND_ADMIN_ID = 1672677287


def active_member(member):
    status = (member or {}).get("status")
    return status in ("member", "administrator", "creator") or (
        status == "restricted" and bool(member.get("is_member"))
    )


class GroupAccess:
    def __init__(self, app):
        self.app = app

    def bound(self):
        return int(self.app.s.get_setting("group_id", self.app.group) or 0)

    def member(self, chat, uid):
        return self.app.api.call("getChatMember", chat_id=chat, user_id=uid) or {}

    def allowed_admin(self, uid, member):
        return uid in self.app.admins and member.get("status") in ADMIN_STATUSES

    def is_primary(self, chat):
        return chat.get("type") in GROUP_TYPES and (chat.get("username") or "").casefold() == PRIMARY_GROUP

    def may_bind(self, chat, uid):
        cid = chat.get("id")
        bound = self.bound()
        if not cid or chat.get("type") not in GROUP_TYPES or uid not in self.app.admins:
            return False
        if cid != bound and (not self.is_primary(chat)
                             or self.app.s.get_setting("approved_group_invite") != cid):
            return False
        return (self.allowed_admin(uid, self.member(cid, uid))
                and self.member(cid, self.app.bot_id).get("status") in ADMIN_STATUSES)

    def bot_membership(self, update):
        chat = update.get("chat") or {}
        cid, kind = chat.get("id"), chat.get("type")
        if not cid or kind not in (*GROUP_TYPES, "channel"):
            return
        old, new = update.get("old_chat_member") or {}, update.get("new_chat_member") or {}
        if not active_member(new):
            if self.app.s.get_setting("approved_group_invite") == cid:
                self.app.s.setting("approved_group_invite", None)
            return
        bound = self.bound()
        target = kind in GROUP_TYPES and (cid == bound or self.is_primary(chat))
        if target and active_member(old):
            # Admin promotions/demotions of the bot are not new invitations.
            return
        uid = (update.get("from") or {}).get("id")
        if target and uid in self.app.admins and self.allowed_admin(uid, self.member(cid, uid)):
            if cid != bound:
                self.app.s.setting("approved_group_invite", cid)
            return
        self.app.api.call("leaveChat", chat_id=cid)
