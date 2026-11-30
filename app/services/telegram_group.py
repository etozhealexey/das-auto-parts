"""Идентификатор закрытой группы по данным Telegram Bot API."""


def private_group_id(chat: object) -> int | None:
    if (
        not isinstance(chat, dict)
        or chat.get("type") not in ("group", "supergroup")
        or chat.get("username")
        or chat.get("active_usernames")
    ):
        return None
    chat_id = chat.get("id")
    return chat_id if type(chat_id) is int and chat_id < 0 else None
