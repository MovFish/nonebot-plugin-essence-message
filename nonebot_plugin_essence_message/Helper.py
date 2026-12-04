import asyncio
import json
from collections.abc import AsyncIterator
from enum import Enum, auto
from pathlib import Path
from time import time
from nonebot.adapters.onebot.v11.bot import Bot
from nonebot.adapters.onebot.v11 import GroupMessageEvent, NoticeEvent
from nonebot.adapters.onebot.v11.message import Message
from typing import Any, ClassVar, Dict, Literal, Optional, Protocol, TypedDict, Union
from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.log import logger
from nonebot.permission import Permission
from pydantic import BaseModel, field_validator, model_validator

from .dataset import DatabaseHandler, EssenceRow
from .msg import Msg, resolve_media_source


async def _notice_permission(event: NoticeEvent, bot: "Bot") -> bool:
    try:
        user_id = event.user_id  # type: ignore
        member_info = await bot.get_group_member_info(group_id=event.group_id, user_id=user_id)  # type: ignore
    except Exception:
        return False
    return (
        f"{bot.adapter.get_name().split(maxsplit=1)[0].lower()}:{user_id}"
        in bot.config.superusers
        or str(user_id) in bot.config.superusers
        or member_info["role"] == "admin"  # type: ignore
        or member_info["role"] == "owner"  # type: ignore
    )


NoticePermission: Permission = Permission(_notice_permission)


async def whale_essnece_set(
    enable_whale: bool, group_id: int, message_id: int, is_add: bool, bot: "Bot"
):
    if enable_whale:
        await bot.set_msg_emoji_like(
            message_id=message_id, emoji_id="128051", set=is_add
        )
    else:
        if is_add:
            await bot.set_essence_msg(message_id=message_id)
        else:
            await bot.delete_essence_msg(message_id=message_id)


class _EmojiLike(BaseModel):
    emoji_id: str
    count: int


class _GroupReactionNoticeEvent(NoticeEvent):
    reaction_id: ClassVar[str]
    message_id: int
    group_id: int
    user_id: int
    notice_type: Literal["group_msg_emoji_like"]
    is_add: bool
    likes: list[_EmojiLike]

    @model_validator(mode="before")
    @classmethod
    def _normalize_direction(cls, data: Any) -> Any:
        if isinstance(data, dict) and "is_add" not in data:
            sub_type = data.get("sub_type")
            if sub_type in ("add", "remove"):
                return {**data, "is_add": sub_type == "add"}
        return data

    @field_validator("likes")
    @classmethod
    def _require_matching_emoji(cls, likes: list[_EmojiLike]) -> list[_EmojiLike]:
        if not any(like.emoji_id == cls.reaction_id for like in likes):
            raise ValueError(f"notice does not contain emoji {cls.reaction_id}")
        return likes

    @property
    def sub_type(self) -> str:
        return "add" if self.is_add else "remove"


class ReactGoodNoticeEvent(_GroupReactionNoticeEvent):
    reaction_id = "76"

    @property
    def count(self) -> int:
        return next(like.count for like in self.likes if like.emoji_id == self.reaction_id)


class ReactWhaleNoticeEvent(_GroupReactionNoticeEvent):
    reaction_id = "128051"

    @property
    def operator_id(self) -> int:
        return self.user_id


class EssenceEvent(NoticeEvent):
    group_id: int
    notice_type: Literal["essence"]
    sub_type: Union[Literal["add"], Literal["delete"]]
    sender_id: int
    message_id: Optional[int] = None
    operator_id: int


class GoodCounter:
    cache_file: Path
    good_bound: int

    def __init__(self, cache_file: Path, good_bound: int):
        self.cache_file = cache_file
        self.good_bound = good_bound
        if self.cache_file.exists():
            with self.cache_file.open("r", encoding="utf-8") as f:
                try:
                    self.goodmap = json.load(f)
                except json.JSONDecodeError:
                    self.goodmap = {}
        else:
            self.goodmap = {}

    def _save(self) -> None:
        self.cache_file.parent.mkdir(parents=True, exist_ok=True)
        with self.cache_file.open("w", encoding="utf-8") as f:
            json.dump(self.goodmap, f, ensure_ascii=False, indent=4)

    def get(self, message_session: str) -> int:
        return self.goodmap.get(message_session, 0)

    def add(self, message_session: str) -> int:
        self.goodmap[message_session] = self.goodmap.get(message_session, 0) + 1
        self._save()
        return self.goodmap[message_session]

    def remove(self, message_session: str) -> int:
        self.goodmap[message_session] = max(0, self.goodmap.get(message_session, 0) - 1)
        self._save()
        return self.goodmap[message_session]

    def modify(self, message_session: str, count: int) -> int:
        self.goodmap[message_session] = count
        self._save()
        return self.goodmap[message_session]

    def too_good_to_essence(self, message_session: str) -> bool:
        return self.get(message_session) >= self.good_bound


class SaveData(TypedDict):
    time: int
    group_id: int
    sender_id: int
    operator_id: int
    message_type: str
    message_data: str


class ArchiveResult(Enum):
    EMPTY = auto()
    INSERTED = auto()
    ALREADY_ARCHIVED = auto()


class SaveMsg:
    msg_data: SaveData
    db: DatabaseHandler

    def __init__(
        self,
        db: DatabaseHandler,
        msg: dict[str, Any],
        bot: "Bot",
        timestamp: int,
        group_id: int,
        sender_id: int,
        operator_id: int,
    ) -> None:
        self.db = db
        self.msg = msg
        self.bot = bot
        message_time = msg.get("time")
        self.timestamp = message_time if isinstance(message_time, int) else timestamp
        self.group_id = group_id
        self.sender_id = sender_id
        self.operator_id = operator_id

    async def add_to_dataset(self, *, require_complete: bool = False) -> ArchiveResult:
        data = await Msg.from_onebot(
            self.msg,
            self.bot,
            Path(self.db.db_path).parent / "img",
            Path(self.db.db_path).parent,
            require_complete=require_complete,
        )
        data.prune_empty_children()
        data = data.normalize_root()
        if not data.has_content():
            logger.warning(
                "精华消息没有可持久化内容, 跳过保存: group_id={} sender_id={}",
                self.group_id,
                self.sender_id,
            )
            return ArchiveResult.EMPTY
        self.msg_data = {
            "time": self.timestamp,
            "group_id": self.group_id,
            "sender_id": self.sender_id,
            "operator_id": self.operator_id,
            "message_type": data.type,
            "message_data": data.serialize(),
        }
        inserted = await self.db.insert_data(self.msg_data)
        if inserted:
            await get_name(
                self.db, self.bot, self.group_id, self.sender_id, False
            )  # 设精更新用户昵称
        return ArchiveResult.INSERTED if inserted else ArchiveResult.ALREADY_ARCHIVED

    async def del_from_dataset(self):
        data = await Msg.from_onebot(
            self.msg,
            self.bot,
            Path(self.db.db_path).parent / "img",
            Path(self.db.db_path).parent,
        )
        data.prune_empty_children()
        data = data.normalize_root()
        if not data.has_content():
            logger.warning(
                "精华消息没有可用于删除匹配的内容: group_id={} sender_id={}",
                self.group_id,
                self.sender_id,
            )
            return False
        self.msg_data = {
            "time": self.timestamp,
            "group_id": self.group_id,
            "sender_id": self.sender_id,
            "operator_id": self.operator_id,
            "message_type": data.type,
            "message_data": data.serialize(),
        }
        return await self.db.delete_data(self.msg_data)


class RateLimiter:
    def __init__(self, limit: int, reset_interval: int, cooldown: int):
        self.limit: int = limit
        self.reset_interval: int = reset_interval
        self.cooldown: int = cooldown
        self.random_count: Dict[str, int] = {}
        self.first_time_count: Dict[str, int] = {}
        self.last_time_count: Dict[str, int] = {}

    def reach_limit(self, session_id: str) -> bool:
        current_time = int(time())
        if (
            session_id not in self.random_count
            or current_time - self.first_time_count[session_id] >= self.reset_interval
        ):
            self.random_count[session_id] = 0
            self.first_time_count[session_id] = current_time
            self.last_time_count[session_id] = current_time - 10 - self.cooldown
        reach_CD = (current_time - self.last_time_count[session_id]) < self.cooldown
        reach_limit = self.random_count[session_id] >= self.limit or reach_CD
        self.last_time_count[session_id] = current_time
        self.random_count[session_id] += int(not reach_CD)

        return reach_limit


async def get_name(
    db: DatabaseHandler, bot: Bot, group_id: int, id: int, use_cache: bool = True
) -> str:
    ti = int(time())
    i = await db.get_latest_nickname(group_id, id)
    if i == None:
        try:
            sender = await asyncio.wait_for(
                bot.get_group_member_info(group_id=group_id, user_id=id), 3
            )
            name = (
                sender["nickname"]
                if (sender["card"] == None or sender["card"] == "")
                else sender["card"]
            )
            await db.insert_user_mapping(
                name, sender["group_id"], sender["user_id"], ti
            )
            return name
        except:
            return "<unknown>"
    else:
        if not use_cache:
            try:
                sender = await asyncio.wait_for(
                    bot.get_group_member_info(
                        group_id=group_id, user_id=id, no_cache=True
                    ),
                    2,
                )
                name = (
                    sender["nickname"]
                    if (sender["card"] == None or sender["card"] == "")
                    else sender["card"]
                )
                await db.insert_user_mapping(
                    name,
                    sender["group_id"],
                    sender["user_id"],
                    ti,
                )
                return name
            except:
                return i[0]
        else:
            return i[0]


class SendMsg:
    data: Msg

    def __init__(
        self,
        data: Msg,
        db: DatabaseHandler,
        bot: "Bot",
        group_id: int,
        depth: int = 0,
    ) -> None:
        self.data = data
        self.db = db
        self.bot = bot
        self.group_id = group_id
        self.depth = depth

    async def get_name(self, id: int) -> str:
        return await get_name(self.db, self.bot, self.group_id, id)

    async def get_msg(self, *, prefix: str = "") -> Message:
        messages = self.data.children if self.data.type == "group" else [self.data]
        result = Message(MessageSegment.text(prefix)) if prefix else Message()
        depth = self.depth
        line_start = not prefix or prefix.endswith("\n")
        after_reply = False
        database_dir = Path(self.db.db_path).parent
        async for part in self._segments(messages, self.depth, database_dir):
            if part is None:
                after_reply = True
                continue
            level, segment = part
            text = segment.data["text"] if segment.type == "text" else None
            if text == "":
                continue
            if (after_reply or level != depth) and not line_start:
                if text is None or not text.startswith("\n"):
                    result.append(MessageSegment.text("\n"))
                    line_start = True
            depth = level
            after_reply = False
            if depth == 0:
                result.append(segment)
                line_start = text is not None and text.endswith("\n")
            elif text is None:
                if line_start:
                    result.append(MessageSegment.text(">" * depth + " "))
                result.append(segment)
                line_start = False
            else:
                quote = ">" * depth + " "
                for index, line in enumerate(text.split("\n")):
                    if index:
                        result.append(MessageSegment.text("\n"))
                        line_start = True
                    if line:
                        result.append(
                            MessageSegment.text(quote + line if line_start else line)
                        )
                        line_start = False
        return result

    async def _segments(
        self, messages: list[Msg], depth: int, database_dir: Path
    ) -> AsyncIterator[tuple[int, MessageSegment] | None]:
        for message in messages:
            if message.type == "at":
                qq = message.data.get("qq", 0)
                if str(qq) == "all":
                    name = "全体成员"
                else:
                    try:
                        name = await self.get_name(int(qq))
                    except (TypeError, ValueError):
                        name = str(message.data.get("name", qq))
                yield depth, MessageSegment.text(f"@{name} ")
            elif message.type == "image":
                source = resolve_media_source(message.data, database_dir)
                if source is not None:
                    yield depth, MessageSegment.image(file=source, cache=False)
            elif message.type == "record":
                source = resolve_media_source(message.data, database_dir)
                if source is not None:
                    yield depth, MessageSegment.record(file=source)
            elif message.type == "video":
                continue
            elif message.type == "text":
                text = str(message.data.get("text", ""))
                if text:
                    yield depth, MessageSegment.text(text)
            elif message.type == "reply":
                has_quote = False
                async for part in self._segments(
                    message.children, depth + 1, database_dir
                ):
                    has_quote = True
                    yield part
                if has_quote:
                    # Adjacent replies also start new lines at the same depth.
                    yield None
            elif message.type in {"node", "forward"} and message.children:
                sender = message.data.get("nickname")
                if not isinstance(sender, str):
                    sender_data = message.data.get("sender")
                    sender = (
                        sender_data.get("nickname")
                        if isinstance(sender_data, dict)
                        else None
                    )
                if sender:
                    yield depth, MessageSegment.text(f"\n{sender}: ")
                async for part in self._segments(message.children, depth, database_dir):
                    yield part
            elif message.type == "face":
                try:
                    face_id = int(message.data.get("id", 0))
                except (TypeError, ValueError):
                    continue
                yield depth, MessageSegment.face(face_id)
            else:
                yield depth, MessageSegment(type=message.type, data=message.data)


async def render_query_entry(
    db: DatabaseHandler,
    row: EssenceRow,
    bot: Bot,
    *,
    target_group_id: int,
    include_name: bool,
) -> tuple[str, Message]:
    _, group_id, sender_id, _, message_type, message_data = row
    name = await get_name(db, bot, group_id, sender_id)
    display_name = name if group_id == target_group_id else f"{name}(群 {group_id})"
    rendered = SendMsg(
        Msg.from_database(message_type, message_data),
        db,
        bot,
        group_id,
    )
    result = await rendered.get_msg(prefix=f"{display_name}:" if include_name else "")
    result.reduce()
    return display_name, result


class QueryResultMatcher(Protocol):
    async def finish(self, message: Any = None) -> None: ...


async def send_query_results(
    matcher: QueryResultMatcher,
    db: DatabaseHandler,
    event: GroupMessageEvent,
    bot: Bot,
    rows: list[EssenceRow],
) -> None:
    if len(rows) == 1:
        _, message = await render_query_entry(
            db,
            rows[0],
            bot,
            target_group_id=event.group_id,
            include_name=True,
        )
        await matcher.finish(message)
        return

    rendered = await asyncio.gather(
        *[
            render_query_entry(
                db,
                row,
                bot,
                target_group_id=event.group_id,
                include_name=False,
            )
            for row in rows
        ]
    )
    nodes = []
    for row, (name, message) in zip(rows, rendered):
        bot_id = int(bot.self_id)
        bot_name = await get_name(db, bot, event.group_id, bot_id)
        if row[4] == "text":
            content = MessageSegment.text(f"{name}:") + message
            nodes.append(MessageSegment.node_custom(bot_id, bot_name, content))
        else:
            nodes.append(
                MessageSegment.node_custom(
                    bot_id,
                    bot_name,
                    MessageSegment.text(name),
                )
            )
            nodes.append(MessageSegment.node_custom(bot_id, bot_name, message))
    try:
        await bot.send_group_forward_msg(group_id=event.group_id, messages=nodes)
    except Exception:
        logger.exception("合并转发发送失败, 降级为普通消息")
        fallback = Message()
        for index, (row, (name, message)) in enumerate(zip(rows, rendered)):
            if index:
                fallback += MessageSegment.text("\n\n")
            separator = "" if row[4] == "text" else "\n"
            fallback += MessageSegment.text(f"{name}:{separator}")
            fallback += message
        fallback.reduce()
        await matcher.finish(fallback)
    await matcher.finish()
