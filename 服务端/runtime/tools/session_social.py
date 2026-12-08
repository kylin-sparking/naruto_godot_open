"""Friends, parties, families, tutors, mail, trade and chat.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits SocialMixin."""
from __future__ import annotations

import json
import struct
import time
from dataclasses import asdict, replace
from game_data_catalog import GAME_DATA_CATALOG, ItemId, QuestObjectiveKind, StatType
from game_entities import InventoryItem, PetPosition
from game_rules import FLOWER_GIFT_OPTIONS, ROSE_ITEM_ID
from multiplayer_backend import TUTOR_LEVEL, TUTOR_MAX_STUDENTS, TUTOR_STUDENT_MIN_LEVEL
from protocol import ClientOpcode, ServerOpcode, op
from server_support import (
    BeginUiEffect,
    CombatBuffType,
    FAMILY_CREATE_COST,
    FIND_ENEMY_ITEM_ID,
    InventoryCapacityError,
    InventoryType,
    NYA208_CHARM_COLORS,
    PartyState,
    PetResponseAction,
    QuestState,
    SinglePlayerState,
    TradeState,
    build_original_object_buffer,
)
from typing import Any
from world_map import MonsterState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class SocialMixin:
    def _flower_snapshot(self, viewer_account_id: int | None = None) -> dict[str, Any]:
        """Build one account-backed flower panel snapshot for online or offline views."""
        viewer_id = self.account_id if viewer_account_id is None else int(viewer_account_id)
        snapshot = self.accounts.flower_snapshot(viewer_id, self.account_id)
        return snapshot or {
            "friendly": 0,
            "totalFlowers": 0,
            "weeklyFlowers": 0,
            "todayReceiveCount": 0,
            "logs": [],
        }

    @staticmethod
    def _flower_send_elapsed(value: dict[str, Any]) -> int:
        """Turn a stored absolute send timestamp into FlowerSenderInfo.sendTime.

        ``MarryZengHuaLogCell.updateView:115-139`` renders this field as an *age*
        (刚刚 / %1分钟前 / %1小时前 / %1天前) and ``FlowerCharInfo.decode:76`` sorts
        the log ascending by it, so the original wire value is elapsed seconds --
        an absolute epoch would print "29 million minutes ago" and put the newest
        flower last.
        """
        return max(0, int(time.time()) - int(value.get("timestamp", 0)))

    def _flower_options(
        self,
        reward_level: int | None = None,
    ) -> list[tuple[int, float, int, int, int, int]]:
        """Return flower choices whose displayed exp belongs to the sender."""
        level = self.character.level if reward_level is None else int(reward_level)
        return [
            (
                count,
                float(self._flower_experience(count, level)),
                int(config["cost"]),
                int(config["friendly"]),
                0,
                int(config["item_id"]),
            )
            for count, config in FLOWER_GIFT_OPTIONS.items()
        ]

    def _original_flower_character_info_payload(
        self,
        viewer_account_id: int | None = None,
        reward_level: int | None = None,
    ) -> bytes:
        """Serialize FlowerCharInfo exactly in the unpacked client's decode order."""
        snapshot = self._flower_snapshot(viewer_account_id)
        logs = list(snapshot["logs"])
        body = bytearray(
            struct.pack(
                "<6i",
                self.character.character_id,
                self._current_character_face(),
                int(snapshot["friendly"]),
                int(snapshot["totalFlowers"]),
                int(snapshot["weeklyFlowers"]),
                len(logs),
            )
        )
        for value in logs:
            body.extend(self._original_utf(str(value.get("senderName", "-"))))
            body.extend(
                struct.pack(
                    "<7i",
                    int(value.get("senderCharacterId", 0)),
                    max(1, int(value.get("count", 1))),
                    self._flower_send_elapsed(value),
                    int(value.get("senderFace", 0)),
                    int(value.get("senderJob", 0)),
                    max(1, int(value.get("senderLevel", 1))),
                    int(value.get("flowerItemId", ROSE_ITEM_ID)),
                )
            )
        options = self._flower_options(reward_level)
        body.extend(struct.pack("<i", len(options)))
        for count, experience, cost, friendly, gift_type, item_id in options:
            body.extend(
                struct.pack(
                    "<id4i",
                    count,
                    experience,
                    cost,
                    friendly,
                    gift_type,
                    item_id,
                )
            )
        return bytes(body)

    def _original_party_character_payload(self, raw_row: str) -> bytes:
        """Serialize one PartyCharacter from the shared ampersand row."""
        values = raw_row.split("&")
        values.extend(["0"] * (8 - len(values)))
        return b"".join(
            (
                struct.pack("<i", self._safe_int(values[0], 0)),
                self._original_utf(values[1]),
                struct.pack(
                    "<ii",
                    self._safe_int(values[2], 0),
                    self._safe_int(values[3], 0),
                ),
                self._original_utf(values[4]),
                struct.pack(
                    "<iii",
                    self._safe_int(values[5], -1),
                    self._safe_int(values[6], 0),
                    self._safe_int(values[7], 0),
                ),
            )
        )

    def _original_party_status_payload_from_fields(
        self,
        party_id: int,
        leader_id: int,
        party_name: str,
        raw_members: str,
    ) -> bytes:
        """Serialize PartyStatus plus its ArrayCodec member list."""
        members = [row for row in raw_members.split("@") if row and row != "-"]
        return b"".join(
            (
                struct.pack("<ii", party_id, leader_id),
                self._original_utf(party_name),
                struct.pack("<H", len(members)),
                *(self._original_party_character_payload(row) for row in members),
            )
        )

    def _original_friend_row_objects(
        self,
        raw_row: str,
        friend_type: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Convert the shared friend row into entrylist and infolist objects."""
        values = raw_row.split("&")
        values.extend(["0"] * (11 - len(values)))
        character_id = self._safe_int(values[0], 0)
        info = {
            "charId": character_id,
            "channelId": self._safe_int(values[10], -1),
            "face": self._safe_int(values[2], 0),
            "gender": self._safe_int(values[3], 0),
            "job": self._safe_int(values[4], 0),
            "level": self._safe_int(values[5], 1),
            "name": values[6],
            "isCouple": self._safe_int(values[7], 0),
        }
        entry = {
            "charId": character_id,
            "degree": self._safe_int(values[8], 0),
            "friendType": friend_type,
        }
        return entry, info

    @staticmethod
    def _family_display_flag_style(family: dict[str, Any]) -> int:
        """Map the stored raw flag style into the level-specific color family."""
        level = max(1, min(10, int(family.get("flagLevel", 1) or 1)))
        style = max(1000, int(family.get("flagStyle", 1000) or 1000))
        return level * 1000 + (style % 1000)

    def _family_flag_identity_payload(
        self,
        character_id: int | None = None,
    ) -> str | None:
        """Encode the overhead family emblem for a visible player."""
        family = self._current_family()
        if family is None and self.store.state.progression.family_joined:
            family = {
                "flagName": self.store.state.progression.family_flag_name,
                "flagLevel": self.store.state.progression.family_flag_level,
                "flagStyle": self.store.state.progression.family_flag_style,
            }
        if family is None:
            return None
        return (
            f"{op(ServerOpcode.BANGHUI)}:21:{character_id or self.character.character_id}:"
            f"{self._family_display_flag_style(family)}:"
            f"{str(family.get('name') or '-')[:40]}"
        )

    def _send_family_flag_identity(self, *, visible: bool = False) -> None:
        """Apply this player's family emblem locally and optionally to peers."""
        payload = self._family_flag_identity_payload()
        if payload is None:
            return
        if visible:
            self._send_visible(payload)
        else:
            self.send_text(payload)

    def _send_family_flag_clear(self, *, visible: bool = False) -> None:
        """Remove a stale family emblem after leaving or being expelled."""
        payload = (
            f"{op(ServerOpcode.BANGHUI)}:21:{self.character.character_id}:0:-"
        )
        if visible:
            self._send_visible(payload)
        else:
            self.send_text(payload)

    def _copy_party_members(self, config: dict[str, Any]) -> list[FakeFlashSession]:
        """Return eligible same-line party members according to the authored team type."""
        team_type = self._safe_int(config.get("teamType"), 3)
        if team_type == 1 or self.hub is None:
            return [self]
        party = self.hub.party_for(self.character.character_id)
        if party is None:
            return [self]
        members = [
            member
            for member in self.hub.party_sessions(party)
            if member.entered_game
            and member.line_id == self.line_id
            and member.character.map_id == self.character.map_id
            and member.active_copy_id is None
            and member.active_hero_copy_id is None
        ]
        return members if self in members else [self, *members]

    def _active_copy_live_enemy_count(self) -> int:
        """Count living enemies still present in this copy instance."""
        return sum(
            1
            for monster in self.monsters.values()
            if monster.hp > 0 and not monster.respawn_at
        )

    def _send_flower_character_info(self) -> None:
        """Return the persisted flower panel for the local character."""
        self.send_text(
            ":".join(str(value) for value in self._flower_character_info_fields())
        )

    def _flower_character_info_fields(
        self,
        viewer_account_id: int | None = None,
        reward_level: int | None = None,
    ) -> list[int | float | str]:
        """Build the text bridge representation of FlowerCharInfo."""
        snapshot = self._flower_snapshot(viewer_account_id)
        logs = "@".join(
            "&".join(
                str(value)
                for value in (
                    log.get("senderName", "-"),
                    log.get("senderCharacterId", 0),
                    log.get("count", 1),
                    self._flower_send_elapsed(log),
                    log.get("senderFace", 0),
                    log.get("senderJob", 0),
                    log.get("senderLevel", 1),
                    log.get("flowerItemId", ROSE_ITEM_ID),
                )
            )
            for log in snapshot["logs"]
        ) or "-"
        options = "@".join(
            "&".join(str(value) for value in option)
            for option in self._flower_options(reward_level)
        )
        return [
            op(ServerOpcode.CHAR_INFO), 2, self.character.character_id,
            self._current_character_face(), snapshot["friendly"],
            snapshot["totalFlowers"], snapshot["weeklyFlowers"],
            snapshot["todayReceiveCount"], logs, options,
        ]

    def _account_family_id(self) -> int:
        if not self.account_id:
            return 0
        account = self.accounts.account_by_id(self.account_id)
        return max(0, int(account.get("familyId", 0))) if account else 0

    def _friend_rows_for_account_ids(self, account_ids: Any) -> str:
        """Pack the 11-field friend row for each stored account id, skipping vanished ones."""
        rows: list[str] = []
        for account_id in account_ids or []:
            other = self.accounts.account_by_id(int(account_id))
            if other is None or not other.get("characters"):
                continue
            character = other["characters"][0]
            online = self.hub.session_for_character(int(character["id"])) if self.hub else None
            rows.append(self._friend_row(character, online))
        return "@".join(rows) or "-"

    def _send_friend_list(self) -> None:
        """Expose the canonical five columns: friends / enemies / blocked / recent / requests."""
        if self.hub is not None and self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            friends = enemies = blocked = recent = requests = "-"
            if account is not None:
                friends = self._friend_rows_for_account_ids(account.get("friends", []))
                enemies = self._friend_rows_for_account_ids(account.get("enemies", []))
                blocked = self._friend_rows_for_account_ids(account.get("blocked", []))
                recent = self._friend_rows_for_account_ids(account.get("recentContacts", []))
                requests = self._friend_rows_for_account_ids(account.get("friendRequests", []))
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:2:{friends}:{enemies}:{blocked}:{recent}:{requests}"
            )
            return
        row = self._local_companion_row()
        self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:2:{row}:-:-:-:-")

    def _send_family_invitation(self, family_id: int) -> bool:
        """Send one native family cue from persistent account metadata."""
        family = self.accounts.family_by_id(family_id)
        if family is None:
            return False
        leader = self.accounts.account_by_id(int(family.get("leaderAccountId", 0)))
        character = leader.get("characters", [{}])[0] if leader else {}
        leader_id = int(character.get("id", 0))
        if leader_id <= 0:
            return False
        leader_session = self.hub.session_for_character(leader_id) if self.hub else None
        level = leader_session.character.level if leader_session else int(character.get("level", 1))
        job = leader_session.character.job if leader_session else int(character.get("job", 300))
        face = leader_session._current_character_face() if leader_session else int(character.get("face", 300))
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:16:{character.get('name', '-')}:"
            f"{level}:{job}:{face}:{family.get('name', '-')}:{leader_id}:{family_id}"
        )
        return True

    def _send_empty_friend_list(self) -> None:
        """Compatibility alias retained for older tests and bootstrap callers."""
        self._send_friend_list()

    def _tutor_character_data(
        self,
        account: dict[str, Any],
    ) -> tuple[dict[str, Any], FakeFlashSession | None] | None:
        characters = account.get("characters", [])
        if not characters:
            return None
        character = characters[0]
        online = (
            self.hub.session_for_character(int(character.get("id", 0)))
            if self.hub is not None
            else None
        )
        if online is None:
            return dict(character), None
        live = dict(character)
        live.update(
            {
                "level": online.character.level,
                "job": online.character.job,
                "face": online._current_character_face(),
                "gender": online.character.gender,
            }
        )
        return live, online

    def _tutor_relation_row(
        self,
        account: dict[str, Any],
        relation_type: int,
    ) -> str:
        data = self._tutor_character_data(account)
        if data is None:
            return ""
        character, online = data
        return "&".join(
            str(value)
            for value in (
                int(character.get("id", 0)),
                str(character.get("name", "-")),
                int(character.get("level", 1)),
                int(character.get("job", 300)),
                int(character.get("face", 300)),
                online.line_id if online is not None else -1,
                int(character.get("gender", 0)),
                int(relation_type),
                1,
                0,
                int(account.get("createdAt", int(time.time()))) * 1000,
            )
        )

    def _send_tutor_relation_list(self) -> None:
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return
        rows: list[str] = []
        tutor = self.accounts.account_by_id(int(account.get("tutorAccountId", 0)))
        if tutor is not None:
            row = self._tutor_relation_row(tutor, -2)
            if row:
                rows.append(row)
        for student_account_id in account.get("studentAccountIds", []):
            student = self.accounts.account_by_id(int(student_account_id))
            if student is None:
                continue
            row = self._tutor_relation_row(student, -1)
            if row:
                rows.append(row)
        self.send_text(
            f"{op(ServerOpcode.TUTOR)}:14:{'@'.join(rows) or '-'}"
        )

    def _send_tutor_data_self(self) -> None:
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return
        accept_student = int(account.get("tutorAutoAcceptStudent", 0))
        accept_tutor = int(account.get("tutorAutoAcceptTutor", 0))
        self.send_text(
            f"{op(ServerOpcode.TUTOR)}:15:{accept_student}:{accept_tutor}:"
            f"{3 if accept_student == 3 else 2}:"
            f"{3 if accept_tutor == 3 else 2}:0:0:0"
        )

    def _refresh_tutor_accounts(self, *account_ids: int) -> None:
        if self.hub is None:
            return
        for account_id in {int(value) for value in account_ids if int(value)}:
            session = self.hub.sessions_by_account.get(account_id)
            if session is not None:
                session._send_tutor_relation_list()
                session._send_tutor_data_self()

    def _tutor_candidates(self, want_tutors: bool) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        for account in self.accounts.data.get("accounts", {}).values():
            if int(account.get("id", 0)) == self.account_id:
                continue
            data = self._tutor_character_data(account)
            if data is None:
                continue
            character, _ = data
            level = int(character.get("level", 1))
            if want_tutors:
                if (
                    level < TUTOR_LEVEL
                    or len(
                        {
                            int(value)
                            for value in account.get("studentAccountIds", [])
                        }
                    )
                    >= TUTOR_MAX_STUDENTS
                ):
                    continue
            elif (
                level < TUTOR_STUDENT_MIN_LEVEL
                or level >= TUTOR_LEVEL
                or int(account.get("tutorAccountId", 0))
            ):
                continue
            candidates.append(character)
        return sorted(
            candidates,
            key=lambda value: (
                -int(value.get("level", 1)) if want_tutors else int(value.get("level", 1)),
                int(value.get("id", 0)),
            ),
        )

    @staticmethod
    def _tutor_candidate_row(character: dict[str, Any]) -> str:
        return "&".join(
            str(value)
            for value in (
                int(character.get("id", 0)),
                str(character.get("name", "-")),
                int(character.get("level", 1)),
                int(character.get("job", 300)),
            )
        )

    @staticmethod
    def _tutor_recommended_row(character: dict[str, Any]) -> str:
        # 第 5 段 `job` 是 2026-10-15 补的：原版行件 `TeacherOrPrenticeCell.as:112` 写的是
        # `name + "<br>" + level + JobTool.getJobString(job)` —— 没有职业就画不出
        # 「等级+职业名」那一行（`关系列表` 那一族本来就带 job，见 `_tutor_relation_row`）。
        return "&".join(
            str(value)
            for value in (
                str(character.get("name", "-")),
                int(character.get("id", 0)),
                int(character.get("face", 300)),
                int(character.get("level", 1)),
                int(character.get("job", 300)),
            )
        )

    def _send_tutor_recommendations(self, want_tutors: bool) -> bool:
        """Push the cue payload used by Nya's level-up mentor notification."""
        candidates = self._tutor_candidates(want_tutors)
        if not candidates:
            return False
        rows = "@".join(
            self._tutor_recommended_row(value) for value in candidates
        )
        online_count = sum(
            1
            for value in candidates
            if self.hub is not None
            and self.hub.session_for_character(int(value.get("id", 0))) is not None
        )
        suffix = online_count if want_tutors else len(candidates)
        action = 17 if want_tutors else 18
        self.send_text(f"{op(ServerOpcode.TUTOR)}:{action}:{rows}:{suffix}")
        return True

    def handle_tutor(self, read_str: str) -> None:
        """Persist and synchronize the original opcode-77 tutor lifecycle."""
        fields = self._request_fields(read_str, ClientOpcode.TUTOR)
        if not fields or not self.account_id:
            return
        action = self._safe_int(fields[0], -1)
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return
        if action in {1, 2}:
            want_tutors = action == 1
            candidates = self._tutor_candidates(want_tutors)
            rows = "@".join(self._tutor_candidate_row(value) for value in candidates)
            self.send_text(
                f"{op(ServerOpcode.TUTOR)}:{action}:{rows or '-'}"
            )
            return
        if action in {17, 18} and len(fields) < 2:
            want_tutors = action == 17
            if not self._send_tutor_recommendations(want_tutors):
                self.send_text(f"{op(ServerOpcode.TUTOR)}:{action}:-:0")
            return
        if action in {3, 4, 5, 6, 7, 8, 10, 13, 17} and len(fields) < 2:
            return
        target_id = self._safe_int(fields[1], 0) if len(fields) >= 2 else 0
        owner = self.accounts.character_owner(target_id) if target_id else None
        target_account_id = int(owner[0]["id"]) if owner is not None else 0
        target_session = (
            self.hub.session_for_character(target_id)
            if self.hub is not None and target_id
            else None
        )
        if action == 3 and owner is not None:
            if not (
                TUTOR_STUDENT_MIN_LEVEL
                <= self.character.level
                < TUTOR_LEVEL
            ):
                return
            target_data = self._tutor_character_data(owner[0])
            if target_data is None or int(target_data[0].get("level", 1)) < TUTOR_LEVEL:
                return
            result = self.accounts.request_tutor(
                self.account_id,
                target_account_id,
            )
            if result == "pending" and target_session is not None:
                target_session.send_text(
                    f"{op(ServerOpcode.TUTOR)}:4:"
                    f"{self.character.character_id}:{self.character.name}"
                )
            elif result == "accepted":
                self._refresh_tutor_accounts(self.account_id, target_account_id)
            return
        if action == 4 and owner is not None:
            if (
                self.character.level < TUTOR_LEVEL
                or len({int(value) for value in account.get("studentAccountIds", [])})
                >= TUTOR_MAX_STUDENTS
            ):
                return
            target_data = self._tutor_character_data(owner[0])
            if target_data is None or not (
                TUTOR_STUDENT_MIN_LEVEL
                <= int(target_data[0].get("level", 1))
                < TUTOR_LEVEL
            ):
                return
            result = self.accounts.request_student(
                self.account_id,
                target_account_id,
            )
            if result == "pending" and target_session is not None:
                target_session.send_text(
                    f"{op(ServerOpcode.TUTOR)}:5:"
                    f"{self.character.character_id}:{self.character.name}"
                )
            elif result == "accepted":
                self._refresh_tutor_accounts(self.account_id, target_account_id)
            return
        if action == 5 and target_account_id:
            self.accounts.decide_tutor_request(
                self.account_id,
                target_account_id,
                False,
            )
            return
        if action == 6 and target_account_id:
            self.accounts.decide_student_request(
                self.account_id,
                target_account_id,
                False,
            )
            return
        if action == 7 and target_account_id:
            if self.accounts.decide_tutor_request(
                self.account_id,
                target_account_id,
                True,
            ):
                self._refresh_tutor_accounts(self.account_id, target_account_id)
            return
        if action == 8 and target_account_id:
            if self.accounts.decide_student_request(
                self.account_id,
                target_account_id,
                True,
            ):
                self._refresh_tutor_accounts(self.account_id, target_account_id)
            return
        if action == 9:
            tutor_account_id = int(account.get("tutorAccountId", 0))
            if self.accounts.clear_tutor_relation(self.account_id):
                self._refresh_tutor_accounts(self.account_id, tutor_account_id)
            return
        if action == 10 and target_account_id:
            if self.accounts.clear_tutor_relation(
                target_account_id,
                self.account_id,
            ):
                self._refresh_tutor_accounts(self.account_id, target_account_id)
            return
        if action in {11, 12, 14, 15, 16}:
            # The client exposes reward/shop controls, but the package contains
            # no server-owned gain or exchange formula. Keep authoritative
            # balances at zero and still refresh the original panel contract.
            self._send_tutor_data_self()
            return
        if action == 13 and owner is not None:
            data = self._tutor_character_data(owner[0])
            if data is not None:
                character, _ = data
                self.send_text(
                    f"{op(ServerOpcode.TUTOR)}:16:{target_id}:0:0:"
                    f"{int(character.get('level', 1))}:"
                    f"{character.get('name', '-')}"
                )
            return
        if action == 17 and owner is not None:
            if target_session is not None:
                details = target_session._full_character_info_fields(
                    ServerOpcode.TUTOR,
                    20,
                )
                details.extend((0, 1))
                self.send_text(":".join(str(value) for value in details))
            return
        if action == 18 and len(fields) >= 2:
            self.accounts.set_tutor_auto_setting(
                self.account_id,
                accept_student=self._safe_int(fields[1], 0),
            )
            self._send_tutor_data_self()
            return
        if action == 19 and len(fields) >= 2:
            self.accounts.set_tutor_auto_setting(
                self.account_id,
                accept_tutor=self._safe_int(fields[1], 0),
            )
            self._send_tutor_data_self()

    def handle_friendlist(self, read_str: str) -> None:
        """Add, remove, list, and message real accounts or the legacy companion."""
        fields = self._request_fields(read_str, ClientOpcode.FRIENDLIST)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if self.hub is not None and self.account_id:
            self._handle_multiplayer_friend(action, fields)
            return
        if action == 1 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            if target_id != self.LOCAL_COMPANION_ID:
                return
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:3:0:{self.LOCAL_COMPANION_ID}:101:0:1:"
                f"{self.character.level}:{self.LOCAL_COMPANION_NAME}:0:100:1:FRIEND:"
                f"{int(time.time() * 1000)}"
            )
            self._send_friend_list()
        elif action == 8 and len(fields) >= 3:
            target_id = self._safe_int(fields[1], 0)
            if target_id == self.LOCAL_COMPANION_ID:
                message = ":".join(fields[2:]).replace(":", "：")
                self.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:7:{self.LOCAL_COMPANION_ID}:"
                    f"收到：{message}:{self.LOCAL_COMPANION_NAME}"
                )

    def _friend_row(
        self,
        character: dict[str, Any],
        online: FakeFlashSession | None,
    ) -> str:
        is_couple = 0
        friendly = 100
        if self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            owner = self.accounts.character_owner(int(character["id"]))
            if account is not None and owner is not None:
                target_account_id = int(owner[0]["id"])
                is_couple = int(
                    int(account.get("spouseAccountId", 0)) == target_account_id
                )
                friendly = int(
                    account.get("friendly", {}).get(str(target_account_id), 100)
                )
        return "&".join(
            str(value)
            for value in (
                int(character["id"]),
                0,
                int(character.get("face", 300)),
                int(character.get("gender", 0)),
                int(character.get("job", 1)),
                int(character.get("level", 1)),
                str(character.get("name", "忍者")),
                is_couple,
                friendly,
                int(time.time() * 1000),
                online.line_id if online is not None else -1,
            )
        )

    def _send_flower_gift(self, fields: list[str]) -> None:
        """Settle one of the three authored flower gifts for online or offline targets."""
        target_id = self._safe_int(fields[1], 0)
        count = self._safe_int(fields[2], 0)
        option = FLOWER_GIFT_OPTIONS.get(count)
        owner = self.accounts.character_owner(target_id)
        target = self.hub.session_for_character(target_id) if self.hub else None
        if option is None or owner is None or int(owner[0]["id"]) == self.account_id:
            self._send_character_notice("赠花选项或目标无效。")
            return
        allowed, reason = self.accounts.flower_gift_eligibility(
            self.account_id,
            int(owner[0]["id"]),
        )
        reason_text = {
            "already_sent_today": "每天只能赠花一次。",
            "receiver_daily_limit": "对方今天已收到20次赠花。",
            "invalid_target": "不能向该目标赠花。",
        }
        if not allowed:
            self._send_character_notice(reason_text.get(reason, "当前无法赠花。"))
            return
        item_id = int(option["item_id"])
        item_cost = int(option["cost"])
        if count == 1 and self.store.state.money < item_cost:
            self._send_character_notice("金币不足，需要1000金币。")
            return
        if count != 1 and self._inventory_item_quantity(item_id) < item_cost:
            item_name = "玫瑰花" if item_id == ROSE_ITEM_ID else "蓝色妖姬"
            self._send_character_notice(f"{item_name}数量不足。")
            return
        recorded, reason = self.accounts.record_flower_gift(
            self.account_id,
            int(owner[0]["id"]),
            count=count,
            friendly=int(option["friendly"]),
            flower_item_id=item_id,
            sender_character_id=self.character.character_id,
            sender_name=self.character.name,
            sender_face=self._current_character_face(),
            sender_job=self.character.job,
            sender_level=self.character.level,
            delivered=target is not None,
        )
        if not recorded:
            self._send_character_notice(reason_text.get(reason, "当前无法赠花。"))
            return
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            if count == 1:
                self.store.state.money -= item_cost
            else:
                inventory_changes = self._consume_inventory_quantity(item_id, item_cost)
            self.store.state.progression.flower_sent += count
            self.store.save()
        if count == 1:
            self._send_stats({StatType.MONEY: self.store.state.money})
        for changed_item, removed in inventory_changes:
            if removed:
                self._send_inventory_clear(changed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        experience = self._flower_experience(count, self.character.level)
        if experience > 0:
            self._grant_experience(experience, apply_item_effect=False)
        self._advance_activity(13)
        payload = (
            f"{op(ServerOpcode.FRIENDLIST)}:44:"
            f"{self.character.character_id}:{target_id}:"
            f"{self.character.name}:{count}:{item_id}"
        )
        self.send_text(payload)
        target_name = str(owner[1].get("name", "对方"))
        if target is not None:
            target.send_text(payload)
            target._send_character_notice(
                f"{self.character.name}向你赠送了{count}朵鲜花。"
            )
        self._send_character_notice(f"已向{target_name}赠送{count}朵鲜花。")
        if count >= 20:
            self._broadcast_rare_event(
                f"{self.character.name}一次向{target_name}赠送了{count}朵鲜花！",
                highlights=(self.character.name, target_name, f"{count}朵"),
            )

    def _handle_multiplayer_friend(self, action: int, fields: list[str]) -> None:
        if self.hub is None:
            return
        if action == 0:
            ## 客户端每次打开好友页都发 `127:0`（`请求友列表`）；原版只在登录时推一次，
            ## 本工程多这一发刷新 ⇒ 不认它的话开页永远看登录那一刻的快照。
            self._send_friend_list()
            return
        if action == 1 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None or int(owner[0]["id"]) == self.account_id:
                return
            if not self.accounts.request_friend(
                self.account_id,
                int(owner[0]["id"]),
            ):
                return
            online = self.hub.session_for_character(target_id)
            if online is not None:
                online.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:5:"
                    f"{self.character.character_id}:{self.character.name}"
                )
                online.pending_social_replay_at = time.monotonic() + 0.5
            return
        if action == 2 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            if not self.accounts.accept_friend_request(
                self.account_id,
                int(owner[0]["id"]),
            ):
                return
            online = self.hub.session_for_character(target_id)
            row = self._friend_row(owner[1], online).split("&")
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:3:{row[1]}:{row[0]}:{row[2]}:"
                f"{row[3]}:{row[4]}:{row[5]}:{row[6]}:{row[7]}:{row[8]}:"
                f"{row[10]}:FRIEND:{row[9]}"
            )
            self._send_friend_list()
            if online is not None:
                online._send_friend_list()
            return
        if action == 3 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            self.accounts.set_friend(self.account_id, int(owner[0]["id"]), False)
            self.accounts.set_friend(int(owner[0]["id"]), self.account_id, False)
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:4:{target_id}:FRIEND")
            online = self.hub.session_for_character(target_id)
            if online is not None:
                online.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:4:"
                    f"{self.character.character_id}:FRIEND"
                )
                online._send_friend_list()
            self._send_friend_list()
            return
        if action == 4 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            self.accounts.set_blocked(
                self.account_id,
                int(owner[0]["id"]),
                True,
            )
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:4:{target_id}:FRIEND"
            )
            self._send_friend_list()
            online = self.hub.session_for_character(target_id)
            if online is not None:
                online._send_friend_list()
            return
        if action == 6 and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            self.accounts.set_blocked(
                self.account_id,
                int(owner[0]["id"]),
                False,
            )
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:4:{target_id}:BANNED"
            )
            self._send_friend_list()
            return
        if action == 7 and len(fields) >= 2:
            ## `FriendProcessor.requestDeleteRecent:442-448` 只清「最近」那一页。
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            self.accounts.set_recent_contact(
                self.account_id,
                int(owner[0]["id"]),
                False,
            )
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:4:{target_id}:RECENT")
            self._send_friend_list()
            return
        if action == 8 and len(fields) >= 3:
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            target_account = owner[0]
            if self.account_id in {
                int(value) for value in target_account.get("blocked", [])
            }:
                return
            message = ":".join(fields[2:]).replace(":", "：")
            target = self.hub.session_for_character(target_id)
            if target is not None:
                message = ":".join(fields[2:]).replace(":", "：")
                target.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:7:"
                    f"{self.character.character_id}:{message}:{self.character.name}"
                )
            else:
                self.accounts.add_offline_message(
                    int(target_account["id"]),
                    self.account_id,
                    self.character.character_id,
                    self.character.name,
                    message,
                )
            ## 「最近联系人」= 最近私聊过的人，两边都记（`FriendChatManage` 的最近页）。
            self.accounts.set_recent_contact(
                self.account_id,
                int(target_account["id"]),
            )
            self.accounts.set_recent_contact(
                int(target_account["id"]),
                self.account_id,
            )
            return
        if action == 9 and len(fields) >= 2:
            ## `FriendProcessor.requestDeleteEnemy:450-456`：只清「仇人」那一页。
            target_id = self._safe_int(fields[1], 0)
            owner = self.accounts.character_owner(target_id)
            if owner is None:
                return
            self.accounts.set_enemy(self.account_id, int(owner[0]["id"]), False)
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:4:{target_id}:ENEMY")
            self._send_friend_list()
            return
        if action == 10 and len(fields) >= 2:
            ## `FriendProcessor.requestFindEnemy:26-32` = `127:10:<角色号>`；
            ## 回包 `61:8:<code>[:<线>:<图>:<x>:<y>]`（code 0 成功 / 1 没密卷 / 2 离线）。
            target_id = self._safe_int(fields[1], 0)
            if target_id <= 0:
                return
            target = self.hub.session_for_character(target_id)
            if target is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:8:2")
                return
            with self.store.lock:
                consumed, removed = self._consume_bag_item(FIND_ENEMY_ITEM_ID)
                if consumed is not None:
                    self.store.save()
            if consumed is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:8:1")
                return
            if removed:
                self._send_inventory_clear(consumed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(consumed, from_drop=0)
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:8:0:{target.line_id}:"
                f"{int(target.character.map_id)}:{int(round(target.x))}:{int(round(target.y))}"
            )
            return
        if action == 15 and len(fields) >= 2:
            target = self.hub.session_for_character(self._safe_int(fields[1], 0))
            if target is not None:
                family = target.accounts.family_by_id(
                    int(
                        target.accounts.account_by_id(target.account_id).get(
                            "familyId",
                            0,
                        )
                    )
                )
                self.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:14:{target.character.name}:"
                    f"{target.character.level}:{target.character.job}:"
                    f"{family.get('name', '-') if family else '-'}:"
                    f"{target._current_character_face()}:{target.character.character_id}"
                )
            return
        if action == 20 and len(fields) >= 3:
            target_id = self._safe_int(fields[1], 0)
            target = self.hub.session_for_character(target_id)
            item_id = max(0, self._safe_int(fields[2], 0))
            account = self.accounts.account_by_id(self.account_id)
            owner = self.accounts.character_owner(target_id)
            target_account = owner[0] if owner is not None else None
            if (
                account is None
                or target_account is None
                or int(account.get("spouseAccountId", 0))
                or int(target_account.get("spouseAccountId", 0))
                or not self._is_bond_pair_item(item_id)
                or self._bond_pair_item(item_id) is None
            ):
                self._send_character_notice("羁绊申请失败，请确认双方未结缘且背包中有完整对戒。")
                return
            if not self.accounts.request_bond(
                self.account_id,
                int(target_account["id"]),
                self.character.character_id,
                item_id,
            ):
                self._send_character_notice("羁绊申请失败。")
                return
            family = self.accounts.family_by_id(int(account.get("familyId", 0)))
            if target is not None:
                target.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:17:{self.character.name}:"
                    f"{self.character.level}:{self.character.job}:"
                    f"{family.get('name', '-') if family else '-'}:"
                    f"{self._current_character_face()}:{self.character.character_id}:{item_id}"
                )
                target.pending_social_replay_at = time.monotonic() + 0.5
            self._send_character_notice("羁绊申请已发送。")
            return
        if action == 21 and len(fields) >= 2:
            proposer_id = self._safe_int(fields[1], 0)
            invite = self.accounts.bond_request(self.account_id, proposer_id)
            proposer = self.hub.session_for_character(proposer_id)
            if invite is None or proposer is None:
                self._send_character_notice("羁绊申请已失效。")
                return
            item_id = int(invite.get("itemId", 0))
            pair_item = proposer._bond_pair_item(item_id)
            if pair_item is None or not self._is_bond_pair_item(item_id):
                self.accounts.clear_bond_request(self.account_id, proposer_id)
                self._send_character_notice("对方背包中已没有该对戒，无法结缘。")
                return
            if -50 in self.store.state.inventory or -50 in proposer.store.state.inventory:
                self._send_character_notice("请先卸下当前羁绊戒指。")
                return
            if not self.accounts.set_bond(
                proposer.account_id,
                self.account_id,
                item_id,
            ):
                self._send_character_notice("双方当前状态无法结缘。")
                return
            with proposer.store.lock:
                current = proposer.store.state.inventory.get(pair_item.slot)
                if current is None or current.item_id != item_id or current.quantity <= 0:
                    return
                current.quantity -= 1
                pair_removed = current.quantity == 0
                if pair_removed:
                    proposer.store.state.inventory.pop(current.slot, None)
                proposer_half, proposer_half_created = proposer._add_inventory_item(
                    item_id + 1,
                    1,
                    can_trade=False,
                )
                proposer.store.state.inventory.pop(proposer_half.slot, None)
                proposer_half.slot = -50
                proposer.store.state.inventory[-50] = proposer_half
                proposer.store.save()
            with self.store.lock:
                receiver_half, receiver_half_created = self._add_inventory_item(
                    item_id + 2,
                    1,
                    can_trade=False,
                )
                self.store.state.inventory.pop(receiver_half.slot, None)
                receiver_half.slot = -50
                self.store.state.inventory[-50] = receiver_half
                self.store.save()
            if pair_removed:
                proposer._send_inventory_clear(pair_item.slot, InventoryType.BAG)
            else:
                proposer._send_inventory_update(current, from_drop=0)
            if proposer_half_created:
                proposer._send_inventory_add(proposer_half, from_drop=0)
            else:
                proposer._send_inventory_update(proposer_half, from_drop=0)
            if receiver_half_created:
                self._send_inventory_add(receiver_half, from_drop=0)
            else:
                self._send_inventory_update(receiver_half, from_drop=0)
            ring_stage = max(1, (item_id // 10_000) % 10)
            proposer._ensure_bond_skills(ring_stage)
            self._ensure_bond_skills(ring_stage)
            self.accounts.set_friend(proposer.account_id, self.account_id, True)
            self.accounts.set_friend(self.account_id, proposer.account_id, True)
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:19:{proposer.character.character_id}:"
                f"{item_id}:{proposer.character.name}:{proposer._current_character_face()}:"
                f"{proposer.character.job}"
            )
            proposer.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:20:{self.character.character_id}:"
                f"{item_id}:{self.character.name}:{self._current_character_face()}:"
                f"{self.character.job}"
            )
            self._send_friend_list()
            proposer._send_friend_list()
            return
        if action == 22 and len(fields) >= 2:
            proposer_id = self._safe_int(fields[1], 0)
            invite = self.accounts.bond_request(self.account_id, proposer_id)
            self.accounts.clear_bond_request(self.account_id, proposer_id)
            proposer = self.hub.session_for_character(proposer_id)
            if invite is not None and proposer is not None:
                proposer.send_text(
                    f"{op(ServerOpcode.FRIENDLIST)}:18:{self.character.name}"
                )
            return
        if action == 23:
            spouse_account_id = self.accounts.clear_bond(self.account_id)
            spouse = self.hub.sessions_by_account.get(spouse_account_id)
            self._sync_bond_ring_equipment(notify=True)
            self._remove_bond_skills()
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:23")
            if spouse is not None:
                spouse._sync_bond_ring_equipment(notify=True)
                spouse._remove_bond_skills()
                spouse.send_text(f"{op(ServerOpcode.FRIENDLIST)}:23")
                spouse._send_friend_list()
            self._send_friend_list()
            return
        if action == 14:
            account = self.accounts.account_by_id(self.account_id)
            if account is None or not int(account.get("spouseAccountId", 0)):
                self._send_character_notice("当前没有羁绊，无法领取羁绊戒指。")
                return
            self._sync_bond_ring_equipment(notify=True)
            self._send_all_stats()
            return
        if action == 27 and len(fields) >= 2:
            item_id = self._safe_int(fields[1], 0)
            pair_item = self._bond_pair_item(item_id)
            if pair_item is None or not self._is_bond_pair_item(item_id):
                self._send_character_notice("请放入背包中的完整定情对戒。")
                return
            with self.store.lock:
                current = self.store.state.inventory.get(pair_item.slot)
                if (
                    current is None
                    or current.item_id != item_id
                    or current.quantity <= 0
                ):
                    self._send_character_notice("定情对戒已不在背包中。")
                    return
                upgraded, reason, spouse_account_id = self.accounts.upgrade_bond_ring(
                    self.account_id,
                    item_id,
                )
                if not upgraded:
                    reason_text = {
                        "not_bonded": "当前没有有效羁绊。",
                        "stage_not_higher": "放入戒指的阶数必须高于当前羁绊戒指。",
                        "invalid_ring": "该物品不是有效的定情对戒。",
                    }
                    self._send_character_notice(reason_text.get(reason, "羁绊戒指升阶失败。"))
                    return
                current.quantity -= 1
                removed = current.quantity <= 0
                if removed:
                    self.store.state.inventory.pop(current.slot, None)
                self.store.save()
            if removed:
                self._send_inventory_clear(current.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(current, from_drop=0)
            stage = max(1, (item_id // 10_000) % 10)
            self._sync_bond_ring_equipment(notify=True)
            self._ensure_bond_skills(stage)
            self._send_all_stats()
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:32:{item_id}")
            spouse = self.hub.sessions_by_account.get(spouse_account_id)
            if spouse is not None:
                spouse._sync_bond_ring_equipment(notify=True)
                spouse._ensure_bond_skills(stage)
                spouse._send_all_stats()
                spouse.send_text(f"{op(ServerOpcode.FRIENDLIST)}:32:{item_id}")
            return
        if action == 33:
            account = self.accounts.account_by_id(self.account_id)
            spouse_account = (
                self.accounts.account_by_id(
                    int(account.get("spouseAccountId", 0))
                )
                if account is not None
                else None
            )
            spouse_character = (
                spouse_account.get("characters", [None])[0]
                if spouse_account is not None
                and spouse_account.get("characters")
                else None
            )
            if account is None or spouse_character is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:38:-")
                return
            spouse_online = self.hub.session_for_character(
                int(spouse_character["id"])
            )
            row = "&".join(
                str(value)
                for value in (
                    1,
                    int(account.get("bondAt", 0)),
                    1,
                    self.character.name,
                    spouse_character["name"],
                    spouse_online.line_id if spouse_online is not None else -1,
                    self.character.character_id,
                    spouse_character["id"],
                )
            )
            self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:38:{row}")
            return
        if action == 39 and len(fields) >= 3:
            self._send_flower_gift(fields)
            return
        if action == 16:
            account = self.accounts.account_by_id(self.account_id)
            spouse = (
                self.hub.sessions_by_account.get(
                    int(account.get("spouseAccountId", 0))
                )
                if account is not None
                else None
            )
            if spouse is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:16:-1")
                return
            details = spouse._full_character_info_fields(
                ServerOpcode.FRIENDLIST,
                16,
            )
            details.extend(
                (
                    spouse.character.ap_atk,
                    spouse.character.ap_def,
                    spouse.character.ap_dex,
                    spouse.character.ap_phy,
                    spouse.character.remaining_ap,
                )
            )
            self.send_text(":".join(str(value) for value in details))
            return
        if action == 30:
            account = self.accounts.account_by_id(self.account_id)
            spouse = (
                self.hub.sessions_by_account.get(
                    int(account.get("spouseAccountId", 0))
                )
                if account is not None
                else None
            )
            if spouse is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:36:0:-:-:0:0:0:0:0")
                return
            list_id = spouse._current_mai_list_id()
            mai_root = GAME_DATA_CATALOG.get_mai_list(list_id).get("mai")
            exploded: list[str] = []
            if isinstance(mai_root, dict):
                for raw_mai_id, gate in sorted(
                    mai_root.items(),
                    key=lambda entry: self._safe_int(entry[0], 0),
                ):
                    points = gate.get("pts") if isinstance(gate, dict) else None
                    if not isinstance(points, dict):
                        continue
                    opened = min(
                        len(points),
                        max(
                            0,
                            spouse.store.state.progression.stage_progress.get(
                                f"八门:{list_id}:{raw_mai_id}",
                                0,
                            ),
                        ),
                    )
                    if opened:
                        exploded.append(f"{raw_mai_id}&{opened}")
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:36:{list_id}:"
                f"{'@'.join(exploded) or '-'}:-:"
                f"{spouse._mai_total_point_count(list_id)}:"
                f"{spouse._mai_exploded_point_count(list_id)}:"
                f"{spouse.store.state.progression.mai_shared_exp}:"
                f"{spouse.store.state.progression.mai_shared_exp_count}:1"
            )
            return
        if action == 31:
            account = self.accounts.account_by_id(self.account_id)
            spouse = (
                self.hub.sessions_by_account.get(
                    int(account.get("spouseAccountId", 0))
                )
                if account is not None
                else None
            )
            if spouse is None:
                self.send_text(f"{op(ServerOpcode.FRIENDLIST)}:37:0:0:-")
                return
            self.send_text(
                f"{op(ServerOpcode.FRIENDLIST)}:37:1:{spouse.character.level}:"
                f"{spouse._encode_skill_list()}"
            )
            return
        if action == 24:
            self._send_friend_list()

    def _local_party_members(self) -> str:
        """Encode the player and companion for PartyStatus.decode2/decode9."""
        map_id = self.character.map_id
        player = (
            f"{self.character.character_id}&{self.character.name}&{self.character.job}&"
            f"{self.character.level}&木叶家族&1&{map_id}&{self._current_character_face()}"
        )
        companion = (
            f"{self.LOCAL_COMPANION_ID}&{self.LOCAL_COMPANION_NAME}&1&"
            f"{self.character.level}&木叶家族&1&{map_id}&101"
        )
        return f"{player}@{companion}"

    def _send_local_party_status(self) -> None:
        """Join/update the deterministic two-member local party."""
        self.send_text(
            f"{op(ServerOpcode.PARTY_OPERATION)}:15:{self.LOCAL_PARTY_ID}:"
            f"{self.character.character_id}:木叶小队:{self._local_party_members()}:"
            f"{self.LOCAL_COMPANION_NAME}"
        )

    def handle_party_operation(self, read_str: str) -> None:
        """Create, invite, join, update, and disband real online parties."""
        fields = self._request_fields(read_str, ClientOpcode.PARTY_OPERATION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if self.hub is not None:
            self._handle_multiplayer_party(action, fields)
            return
        if action == 1:
            self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:8")
            self._send_local_party_status()
        elif action in {3, 4, 9, 11, 12}:
            self._send_local_party_status()
        elif action in {2, 7}:
            self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:12")

    def _party_member_row(self, session: FakeFlashSession) -> str:
        return (
            f"{session.character.character_id}&{session.character.name}&"
            f"{session.character.job}&{session.character.level}&-&{session.line_id - 1}&"
            f"{session.character.map_id}&{session._current_character_face()}"
        )

    @staticmethod
    def _party_member_snapshot(session: FakeFlashSession) -> dict:
        return {
            "character_id": session.character.character_id,
            "name": session.character.name,
            "job": session.character.job,
            "level": session.character.level,
            "line_id": session.line_id,
            "map_id": session.character.map_id,
            "face": session._current_character_face(),
        }

    @staticmethod
    def _party_member_row_from_snapshot(info: dict, online: bool) -> str:
        # channelIndex = line_id-1；掉线发 -2（客户端 `_换算队伍` 就是拿它当"离线"）。
        channel = (int(info["line_id"]) - 1) if online else -2
        return (
            f"{int(info['character_id'])}&{info['name']}&{int(info['job'])}&"
            f"{int(info['level'])}&-&{channel}&{int(info['map_id'])}&{int(info['face'])}"
        )

    def _party_status_payload(
        self,
        party: PartyState,
        mode: int = 15,
        suffix: str = "",
    ) -> str:
        # **按 member_ids 发，不按在线会话发**：离线队员要留在名单里（channelIndex=-2）。
        rows: list[str] = []
        live = (
            {session.character.character_id: session for session in self.hub.party_sessions(party)}
            if self.hub is not None
            else {}
        )
        for member_id in party.member_ids:
            session = live.get(member_id)
            if session is not None:
                info = self._party_member_snapshot(session)
                party.member_info[member_id] = info
                rows.append(self._party_member_row(session))
                continue
            info = party.member_info.get(member_id)
            if info is not None:
                rows.append(self._party_member_row_from_snapshot(info, online=False))
        members = "@".join(rows) or "-"
        payload = (
            f"{op(ServerOpcode.PARTY_OPERATION)}:{mode}:{party.party_id}:"
            f"{party.leader_id}:{party.name}:{members}"
        )
        return f"{payload}:{suffix}" if suffix else payload

    def _broadcast_party_status(
        self,
        party: PartyState,
        mode: int = 15,
        suffix: str = "",
    ) -> None:
        if self.hub is None:
            return
        payload = self._party_status_payload(party, mode, suffix)
        members = self.hub.party_sessions(party)
        for member in members:
            member.send_text(payload)
        if mode in {15, 27}:
            for source in members:
                source._broadcast_party_member_stats(party)

    def _party_member_stats_payload(self) -> str:
        return (
            f"{op(ServerOpcode.UPDATE_PARTYMEMBER_STATS)}:"
            f"{self.character.character_id}:{self.character.hp}:"
            f"{self._current_max_hp()}:{self._client_visible_mp()}:"
            f"{self._current_max_mp()}"
        )

    def _broadcast_party_member_stats(
        self,
        party: PartyState | None = None,
    ) -> None:
        if self.hub is None or not self.entered_game:
            return
        current_party = party or self.hub.party_for(self.character.character_id)
        if current_party is None:
            return
        payload = self._party_member_stats_payload()
        for member in self.hub.party_sessions(current_party):
            member.send_text(payload)

    def _handle_multiplayer_party(self, action: int, fields: list[str]) -> None:
        if self.hub is None:
            return
        character_id = self.character.character_id
        if action == 1:
            party = self.hub.create_party(self)
            self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:8")
            # 15 = UPDATE_PARTY_JOIN（原版 `onPartyJoin` 会弹「X 加入队伍」）⇒ 建队只是刷新状态，
            # 走 7 = SILENT_UPDATE（`onPartySilentUpdateLogOnOff`：updatePartyStatus + updataTroopStatus，
            # 不弹字）。原来用 15 且不带名字 ⇒ 客户端会弹一句「 加入队伍」。
            self._broadcast_party_status(party, 7)
            return
        if action == 4 and len(fields) >= 2:
            target = self.hub.session_for_name(fields[1])
            if target is None:
                self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:18")
                return
            party = self.hub.invite_to_party(self, target)
            if party is None:
                self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:17")
                return
            target.send_text(
                f"{op(ServerOpcode.PARTY_OPERATION)}:4:{party.party_id}:"
                f"{self.character.name}"
            )
            return
        if action == 3 and len(fields) >= 2:
            party = self.hub.accept_party_invitation(self, self._safe_int(fields[1], 0))
            if party is None:
                self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:39:0")
                return
            self._broadcast_party_status(party, 15, self.character.name)
            return
        if action == 10:
            visible_parties: dict[int, PartyState] = {}
            for peer in [self, *self.hub.visible_peers(self)]:
                peer_party = self.hub.party_for(peer.character.character_id)
                if peer_party is not None:
                    visible_parties[peer_party.party_id] = peer_party
            encoded_rows: list[str] = []
            for visible_party in visible_parties.values():
                member_rows = [
                    self._party_member_row(member).replace("&", "+")
                    for member in self.hub.party_sessions(visible_party)
                ]
                encoded_rows.append(
                    f"{visible_party.party_id}&{visible_party.leader_id}&"
                    f"{visible_party.name}&{'!'.join(member_rows) or '-'}"
                )
            self.send_text(
                f"{op(ServerOpcode.PARTY_OPERATION)}:36:"
                f"{'@'.join(encoded_rows) or '-'}"
            )
            return
        party = self.hub.party_for(character_id)
        if party is None:
            return
        if action == 2:
            removed_party, sessions = self.hub.remove_from_party(character_id)
            if removed_party is not None:
                # `remove_from_party` 在剩 ≤2 人时会连队一起解散（原版单机服务端就是这条策略）。
                # 解散时剩下的那个人不能再收 14（14 只说明"某人走了"，客户端会留一个 1 人队挂着）；
                # 原版客户端对"队没了"的唯一口径是 12（`onPartyDisband`：清窗 + 撤面板 + partyStatus=null）。
                已解散 = removed_party.party_id not in self.hub.parties
                for member in sessions:
                    if 已解散 and member.character.character_id != character_id:
                        member.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:12")
                        continue
                    member.send_text(
                        f"{op(ServerOpcode.PARTY_OPERATION)}:14:"
                        f"{removed_party.party_id}:{removed_party.leader_id}:"
                        f"{removed_party.name}:-:{character_id}"
                    )
            return
        if action == 7 and party.leader_id == character_id:
            _, sessions = self.hub.remove_from_party(character_id, disband=True)
            for member in sessions:
                member.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:12")
            return
        if action == 5 and party.leader_id == character_id and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            target = self.hub.session_for_character(target_id)
            if target is not None:
                self.hub.remove_from_party(target_id)
                target.send_text(
                    f"{op(ServerOpcode.PARTY_OPERATION)}:13:{target_id}:"
                    f"{target.character.name}:{party.party_id}:{party.leader_id}:"
                    f"{party.name}:-"
                )
                if party.party_id not in self.hub.parties:
                    # 2 人队踢完只剩队长 ⇒ 按原策略整队解散；给队长发 12。
                    # ⚠ 以前这里发 15（把**删人之前**的两人名单广播给**包括被踢者**的所有人）⇒
                    #   被踢者先收 13 清空、再收 15 又填回 2 人，队伍窗看起来"踢不掉"。
                    self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:12")
                else:
                    # 还有 ≥2 人 ⇒ 用 7（SILENT_UPDATE）广播新名单：刷新状态但不弹「X 加入队伍」。
                    self._broadcast_party_status(party, 7)
            return
        if action == 6 and party.leader_id == character_id and len(fields) >= 2:
            target_id = self._safe_int(fields[1], 0)
            if target_id in party.member_ids:
                party.leader_id = target_id
                self._broadcast_party_status(party, 26, str(target_id))
            return
        if action == 8 and party.leader_id == character_id and len(fields) >= 2:
            party.name = fields[1][:20].replace(":", "：")
            # 19 本身就是"改名"的完整通知（原版 `onUpdatePartyName` 写 partyName + updateManifesto）。
            # 以前后面还跟一条 15（广播状态）⇒ 客户端把它当成"有人加入队伍"，弹一句空名字的流水字。
            for member in self.hub.party_sessions(party):
                member.send_text(
                    f"{op(ServerOpcode.PARTY_OPERATION)}:19:{party.name}"
                )
            return
        if action == 9:
            self.send_text(self._party_status_payload(party, 27))
            return
        if action == 11 and len(fields) >= 2:
            # 申请入队（原版 `PartyProcessor.requestPartyMemberApplication` = `120:11:<队号>`）。
            # 回 `59:38` = 一个 PartyCharacter（原版 `handleAction_PARTY_APPLICATION:69-87`），
            # **只发给队长**。本工程文本协议这一条只带两段：`38:<角色号>:<名字>`
            # （客户端 `_handle_party_text` 的 `38:` 就按这两段读）。
            队号 = self._safe_int(fields[1], 0)
            目标队 = self.hub.parties.get(队号)
            if 目标队 is None or len(目标队.member_ids) >= 6:
                self.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:17")
                return
            队长 = self.hub.sessions_by_character.get(目标队.leader_id)
            if 队长 is not None and 队长 is not self:
                队长._pending_party_applicant = self.character.character_id
                队长.send_text(
                    f"{op(ServerOpcode.PARTY_OPERATION)}:38:"
                    f"{self.character.character_id}:{self.character.name}"
                )
            return
        if action == 12 and len(fields) >= 3 and party.leader_id == character_id:
            # 同意入队申请（原版 `requestAcceptPartyApplication(partyId, charName)` = `120:12`）。
            申请者 = self.hub.session_for_name(fields[2])
            if 申请者 is None or len(party.member_ids) >= 6:
                return
            if 申请者.character.character_id in self.hub.party_by_character:
                return
            party.member_ids.append(申请者.character.character_id)
            self.hub.party_by_character[申请者.character.character_id] = party.party_id
            self._broadcast_party_status(party, 15, 申请者.character.name)
            return
        if action == 13 and len(fields) >= 2:
            # 拒绝组队邀请（原版 PacketCreator 里**裸写 13** + 队长名）。
            # 回 `59:23` = 一句名字（客户端 `onDenyRequest:9549` 拼成「X 拒绝了你的组队邀请！」）。
            邀请人 = self.hub.session_for_name(fields[1])
            if 邀请人 is not None:
                邀请人.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:23:{self.character.name}")
            return
        if action == 14 and len(fields) >= 2:
            # 拒绝入队申请（原版裸写 14 + 申请者名）。回 `59:37`（`onDenyPartyApplication`）。
            申请者 = self.hub.session_for_name(fields[1])
            if 申请者 is not None:
                申请者.send_text(f"{op(ServerOpcode.PARTY_OPERATION)}:37:{self.character.name}")
            return

    def _trade_participants(self, trade: TradeState) -> list[FakeFlashSession]:
        if self.hub is None:
            return []
        return [
            session
            for participant_id in (trade.first_id, trade.second_id)
            if (session := self.hub.session_for_character(participant_id)) is not None
        ]

    def _broadcast_trade_snapshot(self, trade: TradeState) -> None:
        """Replay every current offer so a late-created trade window cannot miss state."""
        participants = self._trade_participants(trade)
        for receiver in participants:
            for owner in participants:
                owner_id = owner.character.character_id
                player_slot = 0 if receiver is owner else 1
                receiver.send_text(
                    f"{op(ServerOpcode.PLAYER_INTERACTION)}:4:{player_slot}:"
                    f"{trade.offered_money.get(owner_id, 0)}"
                )
                receiver.send_text(
                    f"{op(ServerOpcode.PLAYER_INTERACTION)}:6:{player_slot}:"
                    f"{trade.offered_cash_money.get(owner_id, 0)}"
                )
                for trade_slot, bag_slot in sorted(
                    trade.offered_slots.get(owner_id, {}).items()
                ):
                    item = owner.store.state.inventory.get(bag_slot)
                    if item is None:
                        continue
                    encoded = owner._encode_item_payload(
                        replace(item, slot=trade_slot)
                    )
                    receiver.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:5:"
                        f"{player_slot}:{encoded}"
                    )
                pet_uid = trade.offered_pets.get(owner_id, 0)
                pet = owner.store.state.pets.get(pet_uid)
                if pet is not None:
                    receiver.send_text(
                        f"{op(ServerOpcode.PLAYER_INTERACTION)}:10:"
                        f"{player_slot}:{owner._encode_pet(pet)}"
                    )

    def _complete_trade(self, trade: TradeState) -> bool:
        """Validate and atomically commit money, cash, items, and pets."""
        if self.hub is None:
            return False
        first = self.hub.session_for_character(trade.first_id)
        second = self.hub.session_for_character(trade.second_id)
        if first is None or second is None:
            return False
        sessions = sorted((first, second), key=lambda value: value.character.character_id)
        with sessions[0].store.lock:
            with sessions[1].store.lock:
                for source in (first, second):
                    money = trade.offered_money.get(source.character.character_id, 0)
                    cash_money = trade.offered_cash_money.get(
                        source.character.character_id,
                        0,
                    )
                    if source.store.state.money < money:
                        return False
                    if source.store.state.cash_money < cash_money:
                        return False
                    offered_bag_slots = list(trade.offered_slots.get(
                        source.character.character_id,
                        {},
                    ).values())
                    if len(offered_bag_slots) != len(set(offered_bag_slots)):
                        return False
                    for bag_slot in offered_bag_slots:
                        if bag_slot not in source.store.state.inventory:
                            return False
                        if not source._item_can_leave_owner(
                            source.store.state.inventory[bag_slot]
                        ):
                            return False
                    pet_uid = trade.offered_pets.get(
                        source.character.character_id,
                        0,
                    )
                    if pet_uid:
                        pet = source.store.state.pets.get(pet_uid)
                        if pet is None or not source._trade_pet_can_leave_owner(pet):
                            return False
                for source, target in ((first, second), (second, first)):
                    offered_count = len(
                        trade.offered_slots.get(source.character.character_id, {})
                    )
                    free_count = sum(
                        1
                        for slot in range(1, target.store.state.bag_capacity + 1)
                        if slot not in target.store.state.inventory
                    )
                    if free_count < offered_count:
                        return False
                    outgoing_pet_count = int(
                        bool(trade.offered_pets.get(target.character.character_id, 0))
                    )
                    incoming_pet_count = int(
                        bool(trade.offered_pets.get(source.character.character_id, 0))
                    )
                    if (
                        len(target.store.state.pets)
                        - outgoing_pet_count
                        + incoming_pet_count
                        > target.store.state.pet_capacity
                    ):
                        return False
                for source, target in ((first, second), (second, first)):
                    money = trade.offered_money.get(source.character.character_id, 0)
                    cash_money = trade.offered_cash_money.get(
                        source.character.character_id,
                        0,
                    )
                    source.store.state.money -= money
                    target.store.state.money += money
                    source.store.state.cash_money -= cash_money
                    target.store.state.cash_money += cash_money
                    for bag_slot in list(
                        trade.offered_slots.get(
                            source.character.character_id,
                            {},
                        ).values()
                    ):
                        source_item = source.store.state.inventory.pop(bag_slot)
                        try:
                            target_item, created = target._add_inventory_item(
                                source_item.item_id,
                                source_item.quantity,
                            )
                        except InventoryCapacityError:
                            source.store.state.inventory[bag_slot] = source_item
                            return False
                        if created:
                            target_slot = target_item.slot
                            target_item.__dict__.update(asdict(source_item))
                            target_item.slot = target_slot
                            target.store.state.inventory[target_slot] = target_item
                        source._send_inventory_clear(bag_slot, InventoryType.BAG)
                        if created:
                            target._send_inventory_add(target_item, from_drop=1)
                        else:
                            target._send_inventory_update(target_item, from_drop=1)
                for source, target in ((first, second), (second, first)):
                    pet_uid = trade.offered_pets.get(
                        source.character.character_id,
                        0,
                    )
                    if not pet_uid:
                        continue
                    pet = source.store.state.pets.pop(pet_uid)
                    new_uid = pet.unique_id
                    while new_uid in target.store.state.pets:
                        new_uid = max(target.store.state.pets, default=90_000) + 1
                    pet.unique_id = new_uid
                    pet.position = op(PetPosition.BAG)
                    target.store.state.pets[new_uid] = pet
                    source.send_text(
                        f"{op(ServerOpcode.PET_ACTION)}:"
                        f"{op(PetResponseAction.DELETE)}:{pet_uid}"
                    )
                    target.send_text(
                        f"{op(ServerOpcode.PET_ACTION)}:"
                        f"{op(PetResponseAction.CREATE)}:"
                        f"{target._encode_pet_update(pet)}"
                    )
                first.store.save()
                second.store.save()
        first._send_stats({StatType.MONEY: first.store.state.money})
        second._send_stats({StatType.MONEY: second.store.state.money})
        first.send_text(
            f"{op(ServerOpcode.CASH_MONEY)}:{first.store.state.cash_money}"
        )
        second.send_text(
            f"{op(ServerOpcode.CASH_MONEY)}:{second.store.state.cash_money}"
        )
        return True

    def _same_family_character(self, character_id: int) -> bool:
        own = self.accounts.account_by_id(self.account_id)
        target_owner = self.accounts.character_owner(character_id)
        return bool(
            own is not None
            and target_owner is not None
            and int(own.get("familyId", 0)) > 0
            and int(own.get("familyId", 0)) == int(target_owner[0].get("familyId", 0))
        )

    def _ninja_3v3_send_snapshot_to_party(self, party: PartyState) -> None:
        if self.hub is None:
            return
        for member in self.hub.party_sessions(party):
            member._send_ninja_3v3_snapshot()

    def _ninja_3v3_party_error(self, message: str) -> None:
        self._send_ninja_3v3_queue_state(0, 0, message)

    def _war_3v3_family_name(self) -> str:
        if self.account_id <= 0:
            return "-"
        account = self.accounts.account_by_id(self.account_id)
        family = (
            self.accounts.family_by_id(int(account.get("familyId", 0)))
            if account is not None
            else None
        )
        return str(family.get("name", "-")) if family is not None else "-"

    def _hokage_charm_chat_prefix(self) -> str:
        """Build trusted chat metadata from persisted unlocked color IDs."""
        name_id = self.store.state.charm_name_color_reward_id
        text_id = self.store.state.charm_text_color_reward_id
        colors = {row[0]: row for row in NYA208_CHARM_COLORS}
        name_row = colors.get(name_id)
        text_row = colors.get(text_id)
        total_charm = self._hokage_collection_charm()[2]
        if (
            name_row is None
            or text_row is None
            or total_charm < name_row[1]
            or total_charm < text_row[1]
        ):
            return ""
        return (
            f"[[CHARM~{name_row[3]:06X}|{name_row[4]:06X}|"
            f"{text_row[5]:06X}|【明星】 ]]"
        )

    def handle_banghui(self, read_str: str) -> None:
        """Serve the original family browser and persistent local membership loop."""
        fields = self._request_fields(read_str, ClientOpcode.BANGHUI)
        action = self._safe_int(fields[0], -1) if fields else -1
        if self.hub is not None and self.account_id:
            if self._handle_multiplayer_family(action, fields):
                return
        if action == 2:
            family_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            if family_id != 1:
                return
            with self.store.lock:
                self.store.state.progression.family_joined = True
                self.store.save()
            # The client must know its family id before action 7 requests member data.
            self._send_family_info()
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:7:{self.character.character_id}"
            )
            return
        if action == 105:
            progression = self.store.state.progression
            row = "&".join(
                (
                    str(self.character.character_id),
                    self.character.name,
                    str(self.character.level),
                    "1",
                    "0",
                    "0",
                    "0",
                    "0",
                    "0",
                    str(progression.family_contribution),
                    "1",
                    "0",
                )
            )
            self.send_text(f"{op(ServerOpcode.BANGHUI)}:6:{row}")
            return
        if action == 102:
            progression = self.store.state.progression
            members = "&".join(
                (
                    self.character.name,
                    str(self.character.level),
                    "1",
                    str(progression.family_contribution),
                    str(progression.family_contribution),
                )
            )
            display_style = self._family_display_flag_style(
                {
                    "flagLevel": progression.family_flag_level,
                    "flagStyle": progression.family_flag_style,
                }
            )
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:1:1:木叶家族:欢迎回家:1:"
                f"{self.character.name}:{self.character.level}:0:1721552400:"
                f"{progression.family_flag_level}:{progression.family_flag_name}:"
                f"{display_style}:{members}"
            )
            return
        if action == 103:
            progression = self.store.state.progression
            display_style = self._family_display_flag_style(
                {
                    "flagLevel": progression.family_flag_level,
                    "flagStyle": progression.family_flag_style,
                }
            )
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:4:{progression.family_flag_name}:"
                f"{progression.family_flag_level}:{display_style}"
            )
            return
        if action == 104:
            self._send_family_contribution()
            return
        if action == 12:
            self._handle_family_contribution(fields[1] if len(fields) > 1 else "")
            return
        if action == 205:
            rows = "@".join(
                f"{item_id}&{count}&{price}"
                for item_id, count, price in self._family_shop_rows()
            )
            self.send_text(f"{op(ServerOpcode.BANGHUI)}:23:{rows}")
            return
        if action == 10:
            progression = self.store.state.progression
            if not progression.family_joined:
                return
            next_level = max(1, int(progression.family_flag_level)) + 1
            if next_level > 10:
                self._send_character_notice("家族旗帜已经达到最高等级。")
                return
            required_items = (16_000_023, 16_000_024, 16_000_025, 16_000_026)
            missing = [
                item_id
                for item_id in required_items
                if self._inventory_item_quantity(item_id) < 1
            ]
            if self.store.state.money < 666 or missing:
                self._send_character_notice("家族升级需要666金币和春夏秋冬书各一本。")
                return
            changes: list[tuple[InventoryItem, bool]] = []
            with self.store.lock:
                for item_id in required_items:
                    changes.extend(self._consume_inventory_quantity(item_id, 1))
                self.store.state.money -= 666
                progression.family_flag_level = next_level
                self.store.save()
            for item, removed in changes:
                if removed:
                    self._send_inventory_clear(item.slot, InventoryType.BAG)
                else:
                    self._send_inventory_update(item, from_drop=0)
            self._send_stats({StatType.MONEY: self.store.state.money})
            self._send_family_info()
            self._send_family_flag_identity(visible=True)
            self._send_all_stats()
            self._send_character_notice(f"家族旗帜已升级到 {next_level} 级。")
            return
        if action == 206:
            item_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            self._buy_family_shop_item(item_id)
            return
        if action == 201:
            self._send_family_boss_schedule()
            return
        if action == 202:
            self._set_family_boss_schedule(fields[1:3])
            return
        if action != 101:
            return
        page_size = max(1, self._safe_int(fields[1], 100)) if len(fields) > 1 else 100
        page_id = max(1, self._safe_int(fields[2], 1)) if len(fields) > 2 else 1
        row = "-"
        if page_id == 1:
            row = "&".join(
                (
                    "1",
                    "1",
                    "木叶家族",
                    self.character.name,
                    str(self.character.character_id),
                    "1",
                    "1",
                    "50",
                    str(self.character.level),
                    "0",
                    "1000",
                    "木叶",
                )
            )
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:3:1:{page_size}:{page_id}:{row}"
        )

    def _current_family(self) -> dict[str, Any] | None:
        """Return only the family persisted on the authenticated account."""
        if not self.account_id:
            return None
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return None
        return self.accounts.family_by_id(int(account.get("familyId", 0)))

    def _current_family_name(self) -> str:
        family = self._current_family()
        return str(family.get("name", "-")) if family is not None else "-"

    def _flag_owner_family(self) -> dict[str, Any] | None:
        """Use only the authenticated character's real family for local flags."""
        return self._current_family()

    def _handle_multiplayer_family(self, action: int, fields: list[str]) -> bool:
        account = self.accounts.account_by_id(self.account_id)
        if account is None:
            return True
        family = self.accounts.family_by_id(int(account.get("familyId", 0)))
        if action == 1 and len(fields) >= 6:
            # 建族先校验并扣除原版的 1000 金币；失败时不扣（先创建成功再扣，
            # 避免重名等情况白扣钱）。
            if self.store.state.money < FAMILY_CREATE_COST:
                self._send_native_server_message(
                    f"创建家族需要 {FAMILY_CREATE_COST} 金币。", 16
                )
                return True
            try:
                family = self.accounts.create_family(
                    self.account_id,
                    fields[2],
                    self._safe_int(fields[1], 1000),
                    fields[3],
                    fields[4],
                    self._safe_int(fields[5], 0),
                )
            except ValueError:
                self.send_text(f"{op(ServerOpcode.BANGHUI)}:2:0:0")
                return True
            with self.store.lock:
                self.store.state.money -= FAMILY_CREATE_COST
                self.store.save()
            self._send_stats({StatType.MONEY: self.store.state.money})
            self.store.state.progression.family_joined = True
            self.store.save()
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:2:1:{family['id']}"
            )
            self._refresh_family_identity(family)
            return True
        if action == 2 and len(fields) >= 2:
            status, family = self.accounts.request_family_join(
                self.account_id,
                self._safe_int(fields[1], 0),
            )
            if status == "joined" and family is not None:
                self.store.state.progression.family_joined = True
                self.store.save()
                self._send_family_info()
                self._send_family_flag_identity(visible=True)
                # 自动同意的族是**直接进族**：和 action 15 一样给全族在线推 `1552:7`，
                # 否则旧成员看不到新人（客户端收到 7 会重拉 105）。
                for member in self._family_online_sessions(family):
                    member.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:7:{self.character.character_id}"
                    )
            elif status == "pending" and family is not None:
                leader = self.accounts.account_by_id(
                    int(family["leaderAccountId"])
                )
                leader_character = (
                    leader.get("characters", [{}])[0] if leader is not None else {}
                )
                leader_session = self.hub.session_for_character(
                    int(leader_character.get("id", 0))
                )
                if leader_session is not None:
                    leader_session.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:8:{self.character.name}:"
                        f"{self.character.character_id}:{self._current_character_face()}:"
                        f"{self.character.level}"
                    )
            return True
        if action == 6:
            self.accounts.leave_family(self.account_id)
            self.store.state.progression.family_joined = False
            self.store.save()
            self._send_family_flag_clear(visible=True)
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:14:{self.character.character_id}:"
                f"{self.character.name}"
            )
            return True
        if action == 3 and len(fields) >= 2:
            invited_family_id = self.hub.family_invites.pop(
                self.character.character_id,
                None,
            )
            if invited_family_id is None:
                invited_family_id = self.accounts.take_family_invite(self.account_id)
            else:
                self.accounts.set_family_invite(self.account_id, 0)
            if invited_family_id is not None:
                invited_family = self.accounts.family_by_id(invited_family_id)
                if invited_family is not None:
                    leader = self.accounts.account_by_id(
                        int(invited_family["leaderAccountId"])
                    )
                    leader_character = (
                        leader.get("characters", [{}])[0] if leader else {}
                    )
                    leader_session = self.hub.session_for_character(
                        int(leader_character.get("id", 0))
                    )
                    if leader_session is not None:
                        leader_session.send_text(
                            f"{op(ServerOpcode.BANGHUI)}:9:{self.character.name}"
                        )
            return True
        if action == 15 and len(fields) >= 2:
            family_id = self._safe_int(fields[1], 0)
            stored_family_id = int(account.get("familyInviteId", 0))
            if (
                self.hub.family_invites.get(self.character.character_id) != family_id
                and stored_family_id != family_id
            ):
                return True
            self.hub.family_invites.pop(self.character.character_id, None)
            self.accounts.set_family_invite(self.account_id, 0)
            joined = self.accounts.join_family(self.account_id, family_id)
            if joined is not None:
                self.store.state.progression.family_joined = True
                self.store.save()
                self._send_family_info()
                self._send_family_flag_identity(visible=True)
                for member in self._family_online_sessions(joined):
                    member.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:7:{self.character.character_id}"
                    )
            return True
        if action == 21 and len(fields) >= 2:
            requested_name = fields[1].strip().casefold()
            available = not any(
                str(value.get("name", "")).casefold() == requested_name
                for value in self.accounts.families()
            )
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:19:{1 if available else 0}"
            )
            return True
        if action == 101:
            page_size = max(1, self._safe_int(fields[1], 100)) if len(fields) > 1 else 100
            page_id = max(1, self._safe_int(fields[2], 1)) if len(fields) > 2 else 1
            rows: list[str] = []
            for value in self.accounts.families()[(page_id - 1) * page_size : page_id * page_size]:
                leader = self.accounts.account_by_id(int(value["leaderAccountId"]))
                leader_character = (
                    leader.get("characters", [{}])[0] if leader is not None else {}
                )
                rows.append(
                    "&".join(
                        str(item)
                        for item in (
                            value["id"],
                            (
                                self.hub.session_for_character(
                                    int(leader_character.get("id", 0))
                                ).line_id
                                if self.hub.session_for_character(
                                    int(leader_character.get("id", 0))
                                )
                                else -1
                            ),
                            value["name"],
                            leader_character.get("name", "-"),
                            leader_character.get("id", 0),
                            value.get("flagLevel", 1),
                            len(value.get("members", [])),
                            50,
                            sum(
                                int(
                                    self.accounts.account_by_id(int(member_id))
                                    .get("characters", [{}])[0]
                                    .get("level", 1)
                                )
                                for member_id in value.get("members", [])
                                if self.accounts.account_by_id(int(member_id)) is not None
                            ),
                            0,
                            self._family_display_flag_style(value),
                            value.get("flagName", "-"),
                        )
                    )
                )
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:3:{len(self.accounts.families())}:"
                f"{page_size}:{page_id}:{'@'.join(rows) or '-'}"
            )
            return True
        if family is None:
            return action in {102, 103, 104, 105}
        is_leader = int(family["leaderAccountId"]) == self.account_id
        # `FamillyMembersWindow.as:369-385`：添加成员 / 开除出族 = 族长**或副族长**（rank 2）。
        # 原版客户端管理菜单只给族长看，但服务端权限按 AS3 的"族长/副族长"放宽，
        # 这样副族长从别的入口（查询窗邀请）发过来时不会被无理由拒掉。
        is_manager = is_leader or int(
            dict(family.get("ranks", {})).get(str(self.account_id), 9999)
        ) == 2
        if action == 20 and is_leader and len(fields) >= 2:
            enabled = self._safe_int(fields[1], 0) != 0
            family = self.accounts.update_family(
                int(family["id"]),
                autoAccept=enabled,
            ) or family
            if enabled:
                for applicant_id in list(family.get("applications", [])):
                    applicant = self.accounts.account_by_id(int(applicant_id))
                    if applicant is None:
                        continue
                    self.accounts.decide_family_application(
                        int(family["id"]),
                        int(applicant_id),
                        True,
                    )
                    applicant_session = self.hub.sessions_by_account.get(
                        int(applicant_id)
                    )
                    if applicant_session is not None:
                        applicant_session.store.state.progression.family_joined = True
                        applicant_session.store.save()
                        applicant_session._send_family_info()
                        applicant_session._send_family_flag_identity(visible=True)
            # 自动同意的开关是**全族可见状态**（客户端复选框读 `1552:15` 第 8 字段），
            # 改完必须让每个在线成员重取摘要，否则只有操作者自己的界面会变。
            for member in self._family_online_sessions(family):
                member.send_text(f"{op(ServerOpcode.BANGHUI)}:7:0")
                member._send_family_info()
            return True
        if action in {13, 14} and is_leader and len(fields) >= 2:
            target_owner = self.accounts.character_owner(
                self._safe_int(fields[1], 0)
            )
            if target_owner is None:
                return True
            accepted = action == 14
            self.accounts.decide_family_application(
                int(family["id"]),
                int(target_owner[0]["id"]),
                accepted,
            )
            target_session = self.hub.session_for_character(
                int(target_owner[1]["id"])
            )
            if target_session is not None:
                if accepted:
                    target_session.store.state.progression.family_joined = True
                    target_session.store.save()
                    target_session._send_family_info()
                    target_session._send_family_flag_identity(visible=True)
                    for member in self._family_online_sessions(family):
                        member.send_text(
                            f"{op(ServerOpcode.BANGHUI)}:7:"
                            f"{target_session.character.character_id}"
                        )
                else:
                    target_session.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:9:{self.character.name}"
                    )
            return True
        if action == 19 and is_manager and len(fields) >= 2:
            target = self.hub.session_for_character(
                self._safe_int(fields[1], 0)
            )
            if target is not None:
                self.hub.family_invites[target.character.character_id] = int(
                    family["id"]
                )
                self.accounts.set_family_invite(target.account_id, int(family["id"]))
                target._send_family_invitation(int(family["id"]))
                target.pending_social_replay_at = time.monotonic() + 0.5
            else:
                target_owner = self.accounts.character_owner(self._safe_int(fields[1], 0))
                if target_owner is not None:
                    self.accounts.set_family_invite(
                        int(target_owner[0]["id"]),
                        int(family["id"]),
                    )
            return True
        if action == 4 and is_manager and len(fields) >= 2:
            target_owner = self.accounts.character_owner(
                self._safe_int(fields[1], 0)
            )
            if (
                target_owner is not None
                and int(target_owner[0]["id"]) != self.account_id
            ):
                self.accounts.leave_family(int(target_owner[0]["id"]))
                target_session = self.hub.session_for_character(
                    int(target_owner[1]["id"])
                )
                for member in self._family_online_sessions(family):
                    member.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:12:{target_owner[1]['id']}:"
                        f"{target_owner[1]['name']}"
                    )
                if target_session is not None:
                    target_session.store.state.progression.family_joined = False
                    target_session.store.save()
                    target_session._send_family_flag_clear(visible=True)
            return True
        if action == 5 and is_leader:
            family_id = int(family["id"])
            members = self.accounts.disband_family(family_id)
            for member_account_id in members:
                member = self.hub.sessions_by_account.get(member_account_id)
                if member is not None:
                    member.store.state.progression.family_joined = False
                    member.store.save()
                    member._send_family_flag_clear(visible=True)
                    member.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:13:{family_id}"
                    )
            return True
        if action == 18 and is_leader and len(fields) >= 2:
            target_owner = self.accounts.character_owner(
                self._safe_int(fields[1], 0)
            )
            if target_owner is not None:
                self.accounts.set_family_leader(
                    int(family["id"]),
                    int(target_owner[0]["id"]),
                )
                for member in self._family_online_sessions(family):
                    # 职务/族长都变了：先让全族重取成员表，再刷摘要（新族长 id 在第 7 字段）。
                    member.send_text(f"{op(ServerOpcode.BANGHUI)}:7:0")
                    member._send_family_info()
            return True
        if action == 22:
            # 弹劾族长（`requestKickBanghuiLeader:764-769`，空载荷）。
            # 原版本地还要求"族长连续 N 天未上线"（`kickLeaderDays`，本机数据表没有这一项）；
            # 本机服务端没有登录时间轴，只做「非族长本人 + 持有弹劾令」两道闸，
            # 不把弹劾整条拦死（这条偏离已写进编年史）。
            if is_leader:
                return True
            with self.store.lock:
                consumed, removed = self._consume_bag_item(15019001)
                if consumed is None:
                    self._send_character_notice(
                        "您没有【弹劾令】道具，请购买后再进行族长弹劾"
                    )
                    return True
                self.store.save()
            if removed:
                self._send_inventory_clear(consumed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(consumed, from_drop=0)
            self.accounts.set_family_leader(int(family["id"]), self.account_id)
            family = self.accounts.family_by_id(int(family["id"])) or family
            for member in self._family_online_sessions(family):
                member.send_text(
                    f"{op(ServerOpcode.BANGHUI)}:7:{self.character.character_id}"
                )
                member._send_family_info()
            return True
        if action == 17 and is_leader and len(fields) >= 3:
            target_owner = self.accounts.character_owner(
                self._safe_int(fields[1], 0)
            )
            if target_owner is not None:
                # 原版职务档（`FamillyManager.as:51-61`）：2 副族长 / 3 长老 / 4 顾问 /
                # 5 精英 / 9999 族员。不在表内的一律按族员（以前 clamp 到 4 会发错职务）。
                requested_rank = self._safe_int(fields[2], 9999)
                if requested_rank not in {2, 3, 4, 5, 9999}:
                    requested_rank = 9999
                ranks = dict(family.get("ranks", {}))
                ranks[str(int(target_owner[0]["id"]))] = requested_rank
                family = self.accounts.update_family(int(family["id"]), ranks=ranks) or family
                for member in self._family_online_sessions(family):
                    member.send_text(
                        f"{op(ServerOpcode.BANGHUI)}:7:"
                        f"{self._safe_int(fields[1], 0)}"
                    )
            return True
        if action == 16 and is_leader and len(fields) >= 3:
            target_owner = self.accounts.character_owner(
                self._safe_int(fields[1], 0)
            )
            if target_owner is not None:
                nicknames = dict(family.get("memberNick", {}))
                nicknames[str(int(target_owner[0]["id"]))] = fields[2][:12].replace(
                    ":",
                    "：",
                )
                self.accounts.update_family(
                    int(family["id"]),
                    memberNick=nicknames,
                )
            return True
        if action == 8 and is_leader and len(fields) >= 2:
            family = self.accounts.update_family(
                int(family["id"]),
                flagName=fields[1][:12].replace(":", "："),
            ) or family
            self._refresh_family_identity(family)
            return True
        if action == 9 and is_leader and len(fields) >= 3:
            family = self.accounts.update_family(
                int(family["id"]),
                flagStyle=max(1000, self._safe_int(fields[2], 1000)),
            ) or family
            self._refresh_family_identity(family)
            return True
        if action == 10 and is_leader:
            current_level = max(1, int(family.get("flagLevel", 1)))
            next_level = current_level + 1
            if next_level > 10:
                self._send_character_notice("家族旗帜已经达到最高等级。")
                return True
            money_cost = 666
            item_costs: dict[str, int] = {
                str(item_id): 1
                for item_id in (16_000_023, 16_000_024, 16_000_025, 16_000_026)
            }
            materials = {
                str(key): max(0, self._safe_int(value, 0))
                for key, value in dict(family.get("materials", {})).items()
            }
            missing_items = [
                (item_id, count - materials.get(item_id, 0))
                for item_id, count in item_costs.items()
                if materials.get(item_id, 0) < count
            ]
            if int(family.get("fund", 0)) < money_cost:
                self._send_character_notice(
                    f"家族资金不足，升级需要 {money_cost} 金币。"
                )
                return True
            if missing_items:
                details = "、".join(
                    f"{self._item_display_name(self._safe_int(item_id, 0), '家族材料')}缺少{count}个"
                    for item_id, count in missing_items
                )
                self._send_character_notice(f"家族升级材料不足：{details}。")
                return True
            for item_id, count in item_costs.items():
                materials[item_id] -= count
            family = self.accounts.update_family(
                int(family["id"]),
                flagLevel=next_level,
                fund=int(family.get("fund", 0)) - money_cost,
                materials=materials,
            ) or family
            self._refresh_family_identity(family)
            self._send_character_notice(f"家族旗帜已升级到 {next_level} 级。")
            return True
        if action == 102:
            members = self._family_member_summaries(family)
            leader_account = self.accounts.account_by_id(int(family["leaderAccountId"]))
            leader_character = leader_account.get("characters", [{}])[0] if leader_account else {}
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:1:{family['id']}:{family['name']}:"
                f"{family.get('notice', '-')}:{len(family.get('members', []))}:"
                f"{leader_character.get('name', '-')}:{sum(int(row[1]) for row in members)}:"
                f"0:{family.get('createdAt', 0)}:{family.get('flagLevel', 1)}:"
                f"{family.get('flagName', '-')}:{self._family_display_flag_style(family)}:"
                f"{'@'.join('&'.join(str(value) for value in row) for row in members) or '-'}"
            )
            return True
        if action == 103:
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:4:{family.get('flagName', '-')}:"
                f"{family.get('flagLevel', 1)}:{self._family_display_flag_style(family)}"
            )
            return True
        if action == 105:
            rows = []
            for member_id in family.get("members", []):
                member = self.accounts.account_by_id(int(member_id))
                summary = member.get("characters", [{}])[0] if member else {}
                state = self._persisted_character_state(summary)
                character = state.character if state is not None else None
                progression = state.progression if state is not None else None
                character_id = (
                    character.character_id
                    if character is not None
                    else self._safe_int(summary.get("id"), 0)
                )
                online = self.hub.session_for_character(character_id)
                contribution = progression.family_contribution if progression else 0
                weekly_contribution = (
                    progression.family_weekly_contribution if progression else 0
                )
                skill_value = (
                    progression.wu_gong_progress
                    or sum(max(0, skill.level) for skill in state.skills.values())
                    if progression is not None and state is not None
                    else 0
                )
                mai_value = (
                    max(0, progression.stages.get("八门", 0)) if progression else 0
                )
                achievement_value = (
                    len(progression.claimed_achievements) if progression else 0
                )
                shengwang_value = max(0, character.shengwang) if character else 0
                boss_value = progression.boss_weekly_kills if progression else 0
                rows.append(
                    "&".join(
                        str(value)
                        for value in (
                            character_id,
                            character.name if character is not None else summary.get("name", "-"),
                            character.level if character is not None else summary.get("level", 1),
                            int(
                                family.get("ranks", {}).get(
                                    str(int(member_id)),
                                    1
                                    if int(member_id)
                                    == int(family["leaderAccountId"])
                                    else 9999,
                                )
                            ),
                            character.job if character is not None else summary.get("job", 300),
                            (
                                online._current_character_face()
                                if online is not None
                                else summary.get("face", 300)
                            ),
                            character.gender if character is not None else summary.get("gender", 0),
                            0,
                            contribution,
                            weekly_contribution,
                            online.line_id if online else -1,
                            family.get("memberNick", {}).get(str(int(member_id)), ""),
                            skill_value,
                            mai_value,
                            achievement_value,
                            shengwang_value,
                            boss_value,
                        )
                    )
                )
            self.send_text(f"{op(ServerOpcode.BANGHUI)}:6:{'@'.join(rows) or '-'}")
            return True
        if action == 7 and int(family["leaderAccountId"]) == self.account_id:
            self.accounts.update_family(
                int(family["id"]),
                notice=":".join(fields[1:])[:80].replace(":", "："),
            )
            for member in self._family_online_sessions(family):
                member._send_family_info()
            return True
        return False

    def _family_member_summaries(self, family: dict[str, Any]) -> list[tuple[Any, ...]]:
        rows: list[tuple[Any, ...]] = []
        for member_id in family.get("members", []):
            account = self.accounts.account_by_id(int(member_id))
            character = account.get("characters", [{}])[0] if account else {}
            state = self._persisted_character_state(character)
            progression = state.progression if state is not None else None
            live_character = state.character if state is not None else None
            contribution = (
                progression.family_contribution if progression is not None else 0
            )
            rows.append(
                (
                    live_character.name if live_character is not None else character.get("name", "-"),
                    live_character.level if live_character is not None else int(character.get("level", 1)),
                    int(
                        family.get("ranks", {}).get(
                            str(int(member_id)),
                            1
                            if int(member_id) == int(family["leaderAccountId"])
                            else 9999,
                        )
                    ),
                    contribution,
                    contribution,
                    contribution,
                )
            )
        return rows

    def _family_online_sessions(
        self,
        family: dict[str, Any],
    ) -> list[FakeFlashSession]:
        if self.hub is None:
            return []
        return [
            session
            for account_id in family.get("members", [])
            if (
                session := self.hub.sessions_by_account.get(int(account_id))
            )
            is not None
        ]

    def _refresh_family_identity(self, family: dict[str, Any]) -> None:
        """Push changed flag identity to every online member and visible map flag."""
        sessions = self._family_online_sessions(family)
        if not sessions:
            sessions = [self]
        payload = (
            f"{op(ServerOpcode.BANGHUI)}:4:{family.get('flagName', '-')}:"
            f"{family.get('flagLevel', 1)}:{self._family_display_flag_style(family)}"
        )
        for session in sessions:
            session._send_family_info()
            session.send_text(payload)
            session._send_family_flag_identity(visible=True)
            session._send_local_flag_spawn(visible=True)
            session._send_all_stats()

    @staticmethod
    def _family_shop_rows() -> tuple[tuple[int, int, int], ...]:
        """Return a small deterministic catalog priced in family contribution."""
        return ((int(ItemId.HEALTH_POTION), 5, 20), (3_000_002, 3, 30))

    @staticmethod
    def _family_contribution_item_ids() -> tuple[int, ...]:
        """Return the five authored family books shown by the stock pane."""
        return (16_000_022, 16_000_023, 16_000_024, 16_000_025, 16_000_026)

    def _send_family_contribution(self) -> None:
        """Populate contribution ranking with all persisted family members."""
        progression = self.store.state.progression
        family = None
        if self.hub is not None and self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            family = (
                self.accounts.family_by_id(int(account.get("familyId", 0)))
                if account is not None
                else None
            )
        members = []
        member_rows: list[tuple[int, dict[str, Any] | None, SinglePlayerState, FakeFlashSession | None]] = []
        if family is not None:
            for member_id in family.get("members", []):
                account = self.accounts.account_by_id(int(member_id))
                summary = account.get("characters", [{}])[0] if account else {}
                online = (
                    self.hub.sessions_by_account.get(int(member_id))
                    if self.hub is not None
                    else None
                )
                state = online.store.state if online is not None else self._persisted_character_state(summary)
                if state is not None:
                    member_rows.append((int(member_id), summary, state, online))
        if not member_rows:
            member_rows.append((self.account_id, None, self.store.state, self))
        for member_id, summary, member_state, member_session in member_rows:
            member_progression = member_state.progression
            member_character = member_state.character
            rank = (
                int(
                    family.get("ranks", {}).get(
                        str(member_id),
                        4,
                    )
                )
                if family is not None
                else 1
            )
            members.append(
                "&".join(
                    (
                        str(member_character.character_id),
                        member_character.name if member_character is not None else str((summary or {}).get("name", "-")),
                        str(member_character.level if member_character is not None else int((summary or {}).get("level", 1))),
                        str(rank),
                        "0",
                        str(member_progression.family_fund),
                        "0",
                        str(member_progression.family_fund),
                        str(member_session.line_id if member_session is not None else -1),
                        str(member_progression.family_contribution),
                        str(member_progression.family_weekly_contribution),
                    )
                )
            )
        family_fund = (
            int(family.get("fund", 0))
            if family is not None
            else progression.family_fund
        )
        materials = dict(family.get("materials", {})) if family is not None else {}
        item_stock = ",".join(
            f"{item_id}&{max(0, self._safe_int(materials.get(str(item_id)), 0))}"
            for item_id in self._family_contribution_item_ids()
        )
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:5:{family_fund}:"
            f"{item_stock}:{'@'.join(members) or '-'}"
        )

    def _handle_family_contribution(self, payload: str) -> None:
        """Consume donated gold/items atomically and credit persistent contribution."""
        family: dict[str, Any] | None = None
        entries: list[tuple[int, int]] = []
        try:
            decoded = json.loads(payload)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, dict):
            rows = [decoded] if "itemid" in decoded else list(decoded.values())
        elif isinstance(decoded, list):
            rows = decoded
        else:
            rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item_id = self._safe_int(row.get("itemid"), -1)
            count = max(0, self._safe_int(row.get("count"), 0))
            if item_id >= 0 and count > 0:
                entries.append((item_id, count))
        if not entries:
            for raw_entry in payload.split("@"):
                values = raw_entry.split("&")
                if len(values) < 2:
                    continue
                item_id = self._safe_int(values[0], -1)
                count = max(0, self._safe_int(values[1], 0))
                if item_id >= 0 and count > 0:
                    entries.append((item_id, count))
        if not entries:
            self.send_text(f"{op(ServerOpcode.BANGHUI)}:17:0:0")
            return
        money = sum(count for item_id, count in entries if item_id == 0)
        item_entries = [(item_id, count) for item_id, count in entries if item_id > 0]
        if money > self.store.state.money or any(
            self._inventory_item_quantity(item_id) < count for item_id, count in item_entries
        ):
            self.send_text(
                f"{op(ServerOpcode.BANGHUI)}:17:{1 if money else 0}:0"
            )
            return
        changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            self.store.state.money -= money
            for item_id, count in item_entries:
                changes.extend(self._consume_inventory_quantity(item_id, count))
            gained = money // 1_000 + sum(count * 5 for _, count in item_entries)
            progression = self.store.state.progression
            progression.family_fund += money
            progression.family_contribution += gained
            progression.family_weekly_contribution += gained
            self.store.save()
        if self.hub is not None and self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            family = (
                self.accounts.family_by_id(int(account.get("familyId", 0)))
                if account is not None
                else None
            )
            if family is not None:
                materials = {
                    str(key): max(0, self._safe_int(value, 0))
                    for key, value in dict(family.get("materials", {})).items()
                }
                for item_id, count in item_entries:
                    key = str(item_id)
                    materials[key] = materials.get(key, 0) + count
                family = self.accounts.update_family(
                    int(family["id"]),
                    fund=int(family.get("fund", 0)) + money,
                    materials=materials,
                ) or family
        for item, removed in changes:
            if removed:
                self._send_inventory_clear(item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(item, from_drop=0)
        if money:
            self._send_stats({StatType.MONEY: self.store.state.money})
        self.send_text(f"{op(ServerOpcode.BANGHUI)}:17:{1 if money else 0}:1")
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:20:"
            f"{self.store.state.progression.family_contribution}"
        )
        refresh_sessions = (
            self._family_online_sessions(family) if family is not None else [self]
        )
        if not refresh_sessions:
            refresh_sessions = [self]
        for session in refresh_sessions:
            session._send_family_contribution()
        self._advance_activity(14)

    def _buy_family_shop_item(self, item_id: int) -> None:
        """Exchange family contribution for one configured stack."""
        row = next((value for value in self._family_shop_rows() if value[0] == item_id), None)
        if row is None:
            return
        _, count, price = row
        progression = self.store.state.progression
        if progression.family_contribution < price or not self._has_inventory_capacity([(item_id, count)]):
            return
        with self.store.lock:
            progression.family_contribution -= price
            item, created = self._add_inventory_item(item_id, count)
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:20:{progression.family_contribution}"
        )

    def _send_family_info(self) -> None:
        """Initialize the client-side family manager with the local family identity."""
        if self.hub is not None and self.account_id:
            account = self.accounts.account_by_id(self.account_id)
            family = (
                self.accounts.family_by_id(int(account.get("familyId", 0)))
                if account is not None
                else None
            )
            if family is not None:
                leader_account = self.accounts.account_by_id(
                    int(family["leaderAccountId"])
                )
                leader_character = (
                    leader_account.get("characters", [{}])[0]
                    if leader_account is not None
                    else {}
                )
                self.send_text(
                    f"{op(ServerOpcode.BANGHUI)}:15:{family['id']}:{family['name']}:"
                    f"{family.get('notice', '-')}:{family.get('createdAt', 0)}:"
                    f"{leader_character.get('id', 0)}:"
                    f"{leader_character.get('name', '-')}:"
                    f"{1 if family.get('autoAccept', False) else 0}"
                )
                # 族长上线/重登时把**还没处理**的入族申请重推一遍（`1552:8`），
                # 否则申请只在点「申请加入」那一刻推给族长，族长不在线就永远看不到。
                # 客户端托盘按 charId 去重，重复推不会叠格。
                if int(family.get("leaderAccountId", 0)) == self.account_id:
                    for applicant_id in family.get("applications", []):
                        applicant = self.accounts.account_by_id(int(applicant_id))
                        if applicant is None:
                            continue
                        applicant_character = applicant.get("characters", [{}])[0]
                        applicant_session = self.hub.session_for_character(
                            int(applicant_character.get("id", 0))
                        )
                        self.send_text(
                            f"{op(ServerOpcode.BANGHUI)}:8:"
                            f"{applicant_character.get('name', '-')}:"
                            f"{applicant_character.get('id', 0)}:"
                            f"{applicant_session._current_character_face() if applicant_session is not None else applicant_character.get('face', 1)}:"
                            f"{applicant_character.get('level', 1)}"
                        )
            return
        self.send_text(
            f"{op(ServerOpcode.BANGHUI)}:15:1:木叶家族:欢迎回家:1721552400:"
            f"{self.character.character_id}:{self.character.name}:0"
        )

    def handle_chat(self, read_str: str) -> None:
        """Echo nearby chat or execute the local all-map teleport command."""
        fields = self._request_fields(read_str, ClientOpcode.CHAT)
        message = fields[-1] if fields else ""
        if not message:
            return
        if self._handle_map_chat_command(message):
            return
        payload = (
            f"{op(ServerOpcode.CHATTEXT)}:{self.character.character_id}:"
            f"{self.character.name}:{message}:0:{int(time.time())}"
        )
        self.send_text(payload)
        if self.hub is not None:
            self.hub.broadcast_visible(self, payload)

    def handle_chat_message(self, read_str: str) -> None:
        """Echo the current client's colon-delimited ChatMessage packet."""
        payload = self._strip_timestamp(read_str)
        prefix = f"{op(ClientOpcode.CHAT_MESSAGE)}:"
        if not payload.startswith(prefix):
            return
        fields = payload[len(prefix) :].split(":")
        if len(fields) < 8:
            return
        char_type, positions, message_type, target_char_type, target_id = fields[:5]
        # Text is the only field that may contain colons. The final two request fields
        # are always the encoded item tag and whisper target name.
        message = ":".join(fields[5:-2]).strip()
        tag = fields[-2] or "-"
        target_name = fields[-1]
        if not message:
            return
        if self._handle_map_chat_command(message):
            return
        safe_message = message.replace(":", "：")
        response_message_type = self._safe_int(message_type, 3)
        if response_message_type == 8 and not self._consume_speaker_for_chat():
            return
        if response_message_type in {7, 8}:
            safe_message = self._hokage_charm_chat_prefix() + safe_message
        response_positions = self._safe_int(positions, 0)
        if response_positions == 0:
            response_positions = {
                3: 8,        # general + overhead speech
                4: 16,       # whisper
                5: 32,       # party
                6: 64,       # guild
                7: 128,      # world; the client renders overhead speech separately
                8: 257,      # speaker channel + top white scrolling notice
            }.get(response_message_type, 8)
        elif response_message_type == 8:
            response_positions |= 257
        response_payload = (
            f"{op(ServerOpcode.CHAT_MESSAGE)}:{response_message_type}:"
            f"{response_positions}:{safe_message}:{self.character.name}:"
            f"{self.character.character_id}:{self.character.level}:{tag}:{target_name}:"
            f"{self._safe_int(target_id, 0)}:{self._safe_int(char_type, 0)}:"
            f"{self._safe_int(target_char_type, 0)}"
        )
        self.send_text(response_payload)
        if self.hub is not None:
            target_character_id = self._safe_int(target_id, 0)
            if response_message_type == 4:
                target = self.hub.session_for_character(target_character_id)
                if target is None and target_name:
                    target = self.hub.session_for_name(target_name)
                if target is not None and target is not self:
                    target.send_text(response_payload)
            elif response_message_type in {7, 8}:
                self.hub.broadcast_world(self, response_payload)
            elif response_message_type in {5, 6}:
                self.hub.broadcast_line(self, response_payload)
            else:
                self.hub.broadcast_visible(self, response_payload)
        target_character_id = self._safe_int(target_id, 0)
        if self.hub is None and response_message_type == 4 and (
            target_character_id == self.LOCAL_COMPANION_ID
            or target_name == self.LOCAL_COMPANION_NAME
        ):
            self.send_text(
                f"{op(ServerOpcode.CHAT_MESSAGE)}:4:16:收到：{safe_message}:"
                f"{self.LOCAL_COMPANION_NAME}:{self.LOCAL_COMPANION_ID}:"
                f"{self.character.level}:-:{self.character.name}:"
                f"{self.character.character_id}:0:0"
            )
        elif self.hub is None and response_message_type == 5:
            self.send_text(
                f"{op(ServerOpcode.CHAT_MESSAGE)}:5:32:队伍收到：{safe_message}:"
                f"{self.LOCAL_COMPANION_NAME}:{self.LOCAL_COMPANION_ID}:"
                f"{self.character.level}:-::0:0:0"
            )

    def _consume_speaker_for_chat(self) -> bool:
        """Consume the GameData-authored horn before publishing a speaker message."""
        raw_config = GAME_DATA_CATALOG.raw_etc.get("laba")
        config = (
            GAME_DATA_CATALOG._decode_section(raw_config)
            if raw_config is not None
            else {}
        )
        item_id = self._safe_int(
            config.get("itemid") if isinstance(config, dict) else 0,
            0,
        )
        if item_id <= 0:
            return False
        with self.store.lock:
            consumed, removed = self._consume_bag_item(item_id)
            if consumed is not None:
                self.store.save()
        if consumed is None:
            self._send_character_notice("你背包中的喇叭不足！")
            return False
        if removed:
            self._send_inventory_clear(consumed.slot, InventoryType.BAG)
        else:
            self._send_inventory_update(consumed, from_drop=0)
        return True

    def _handle_map_chat_command(self, message: str) -> bool:
        """Support `@map next`, `@map prev`, IDs, and unique original map names."""
        normalized = message.strip()
        for prefix in ("@兑换", "@cdk", "@CDK"):
            if normalized.startswith(prefix):
                code = normalized[len(prefix):].strip()
                if not code:
                    self._send_system_chat("用法：@兑换 <兑换码>")
                    return True
                return self._redeem_code(code)
        if normalized.lower().startswith("@portal"):
            portal_id = normalized[len("@portal") :].strip()
            if not portal_id or self._safe_int(portal_id, -1) < 0:
                self._send_system_chat("请靠近传送门后直接点击或使用方向键进入。")
                return True
            self._handle_change_map(f"{op(ClientOpcode.CHANGE_MAP)}:2:{portal_id}")
            return True
        prefixes = ("@map", "@地图")
        prefix = next((item for item in prefixes if normalized.lower().startswith(item.lower())), None)
        if prefix is None:
            return False
        query = normalized[len(prefix) :].strip()
        if query.lower() in ("next", "下一张", "下一个"):
            target_map_id = GAME_DATA_CATALOG.adjacent_map(self.character.map_id, 1)
        elif query.lower() in ("prev", "previous", "上一张", "上一个"):
            target_map_id = GAME_DATA_CATALOG.adjacent_map(self.character.map_id, -1)
        else:
            target_map_id = GAME_DATA_CATALOG.find_map(query) if query else None
        if target_map_id is None:
            self._send_system_chat("用法：@map next、@map prev、@map 唯一地图名。")
            return True
        self._warp_to_map(target_map_id)
        return True

    def _send_system_chat(self, message: str) -> None:
        """Compatibility entry point for ordinary local gameplay feedback."""
        self._send_character_notice(message)

    def _send_comprehensive_chat(self, message: str) -> None:
        """Show one whitelisted local announcement in the comprehensive channel."""
        safe_message = message.replace(":", "：")
        self.send_text(
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:4:{safe_message}:系统:"
            f"0:0:-::0:0:0"
        )

    def _broadcast_system_chat(self, message: str) -> None:
        """Publish one whitelisted comprehensive announcement to every online player."""
        safe_message = message.replace(":", "：")
        payload = (
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:4:{safe_message}:系统:"
            f"0:0:-::0:0:0"
        )
        self.send_text(payload)
        if self.hub is not None:
            self.hub.broadcast_world(self, payload)

    def handle_couple_attack(self, read_str: str) -> None:
        """Validate native couple skills and put protective Buffs on the spouse."""
        fields = self._request_fields(read_str, ClientOpcode.COUPLE_ATTACK)
        if len(fields) < 11 or self.hub is None:
            return
        caster_id = self._safe_int(fields[0], 0)
        target_id = self._safe_int(fields[1], 0)
        skill_id = self._safe_int(fields[5], 0)
        if caster_id != self.character.character_id:
            return
        skill_state = self.store.state.skills.get(skill_id)
        definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
        target = self.hub.session_for_character(target_id)
        account = self.accounts.account_by_id(self.account_id) if self.account_id else None
        spouse_account_id = self._safe_int(
            account.get("spouseAccountId"), 0
        ) if isinstance(account, dict) else 0
        if (
            skill_state is None
            or definition is None
            or definition.effect_type != "couple_protect"
            or target is None
            or target.account_id != spouse_account_id
            or target.character.map_id != self.character.map_id
            or target.line_id != self.line_id
            or target.copy_instance_id != self.copy_instance_id
        ):
            self._send_character_notice("羁绊不在当前地图，无法使用不离不弃。")
            return
        if not self._consume_skill_cast(skill_state, definition):
            return
        skill_level = self._effective_skill_level(skill_state)
        duration_ms = definition.effect_duration_ms(skill_level)
        target._apply_timed_skill_buff(
            buff_type=CombatBuffType.COUPLE_PROTECT,
            skill_id=skill_id,
            skill_level=skill_level,
            value_percent=definition.effect_value(skill_level),
            duration_ms=duration_ms,
        )
        self._send_visible(self._strip_timestamp(read_str), include_self=False)

    def _same_party_as(self, target: FakeFlashSession) -> bool:
        if self.hub is None:
            return False
        own_party = self.hub.party_for(self.character.character_id)
        target_party = self.hub.party_for(target.character.character_id)
        return own_party is not None and own_party is target_party

    def _same_family_as(self, target: "FakeFlashSession") -> bool:
        """同族判定（原版 `FamillyManager.getMemberById`）。10-25 从 `_can_attack_player`
        里抽出来一份，好让"能不能打"与"为什么说不能打"两处共用同一个口径。"""
        own = self.accounts.account_by_id(self.account_id)
        other = self.accounts.account_by_id(target.account_id)
        return bool(
            own is not None
            and other is not None
            and int(own.get("familyId", 0)) != 0
            and int(own.get("familyId", 0)) == int(other.get("familyId", 0))
        )

    def _record_pvp_contacts(self, victim: FakeFlashSession) -> None:
        """被杀的一方把凶手记进「仇人」，双方都进「最近联系人」。"""
        if self.hub is None or not self.account_id or not victim.account_id:
            return
        attacker_owner = self.accounts.character_owner(self.character.character_id)
        victim_owner = self.accounts.character_owner(victim.character.character_id)
        if attacker_owner is None or victim_owner is None:
            return
        attacker_account = int(attacker_owner[0]["id"])
        victim_account = int(victim_owner[0]["id"])
        if attacker_account == victim_account:
            return
        self.accounts.set_enemy(victim_account, attacker_account, True)
        self.accounts.set_recent_contact(attacker_account, victim_account)
        self.accounts.set_recent_contact(victim_account, attacker_account)

    def _grant_party_kill_credit(self, monster: MonsterState) -> None:
        """Share quest credit and assist experience with visible party members."""
        if self.hub is None:
            return
        party = self.hub.party_for(self.character.character_id)
        if party is None:
            return
        visible_ids = {
            peer.character.character_id
            for peer in self.hub.visible_peers(self)
        }
        for member in self.hub.party_sessions(party):
            if (
                member is self
                or member.character.character_id not in visible_ids
                or member._is_dead()
            ):
                continue
            member._grant_experience(
                member._monster_experience_reward(max(1, monster.experience // 2)),
                apply_item_effect=False,
            )
            member._advance_original_quests(
                QuestObjectiveKind.MONSTER,
                monster.template_id,
                1,
                member.character.map_id,
            )
            with member.store.lock:
                quest = member.store.state.quest
                if QuestState(quest.state) == QuestState.ACTIVE:
                    quest.kills = min(member.QUEST_TARGET_KILLS, quest.kills + 1)
                    if quest.kills >= member.QUEST_TARGET_KILLS:
                        quest.state = int(QuestState.READY_TO_COMPLETE)
                member.store.state.progression.total_monster_kills += 1
                # 与击杀者同一把尺子：助战的队友也吃 BOSS 击杀数，否则组队杀完 BOSS
                # 每个人的限时大奖都不动，玩家只会当成 bug。
                if GAME_DATA_CATALOG.get_monster_definition(monster.template_id).boss:
                    member.store.state.activity_boss_kills += 1
                member.store.save()
            member._send_npc_quest_status()

    def _party_experience_rate(self) -> int:
        """客户端「我的队伍」页顶部那句：每多组一个人，怪物总经验增加 5%。

        出处 = 原版文案 `TROOP_TIP_MORE_MEMBER_MORE_EXP`（message 表：「每多组一个人，
        怪物总经验增加 5%」）。只算**同图同线同副本**的队友（与本文件 `_bond_party_experience_rate`
        那套判据同源），自己那一份不算「多」。与配偶 +30 那条**并列**（那是 couple3 技能，别合）。
        """
        if self.hub is None:
            return 0
        party = self.hub.party_for(self.character.character_id)
        if party is None:
            return 0
        same_world = 1
        for member_id in party.member_ids:
            if member_id == self.character.character_id:
                continue
            peer = self.hub.sessions_by_character.get(member_id)
            if (
                peer is not None
                and peer.character.map_id == self.character.map_id
                and peer.line_id == self.line_id
                and peer.copy_instance_id == self.copy_instance_id
            ):
                same_world += 1
        return 5 * max(0, same_world - 1)

    def _bond_party_experience_rate(self) -> int:
        """Apply 同生共死 only for the real spouse in the same party and world."""
        if self.character.level < 30 or self.hub is None:
            return 0
        spouse = self._bond_partner_session()
        party = self.hub.party_for(self.character.character_id)
        if (
            spouse is None
            or party is None
            or spouse.character.character_id not in party.member_ids
            or spouse.character.map_id != self.character.map_id
            or spouse.line_id != self.line_id
            or spouse.copy_instance_id != self.copy_instance_id
        ):
            return 0
        return 30

    def _family_flag_attr_rates(self) -> dict[str, int]:
        """Return authored percentage bonuses from the joined family flag level."""
        if not self.store.state.progression.family_joined:
            return {}
        level = max(1, int(self.store.state.progression.family_flag_level))
        config = GAME_DATA_CATALOG.get_family_flag_config(level)
        attr = config.get("attr") if isinstance(config, dict) else None
        if not isinstance(attr, dict):
            return {}
        return {
            str(key): max(0, self._safe_int(value, 0))
            for key, value in attr.items()
        }

    def _queue_tutorial_once(
        self,
        key: str,
        effect: BeginUiEffect,
        delay_seconds: float = 0.35,
    ) -> bool:
        """Persist a guide and wait until its target window exists before emitting it."""
        with self.store.lock:
            if key in self.store.state.shown_tutorials:
                return False
            self.store.state.shown_tutorials.append(key)
            self.store.state.shown_tutorials.sort()
            self.store.save()
        self.pending_tutorial_effects.append(
            (time.monotonic() + max(0.0, delay_seconds), effect)
        )
        return True

    def _flush_pending_tutorials(self, now: float | None = None) -> None:
        """Emit queued guide effects whose native UI targets have finished opening."""
        current_time = time.monotonic() if now is None else now
        ready = [
            (due_at, effect)
            for due_at, effect in self.pending_tutorial_effects
            if due_at <= current_time
        ]
        self.pending_tutorial_effects = [
            (due_at, effect)
            for due_at, effect in self.pending_tutorial_effects
            if due_at > current_time
        ]
        for _, effect in ready:
            self.send_text(f"{op(ServerOpcode.BEGIN_UI_EFFECT)}:{op(effect)}")

    def _send_tutorial_once(self, key: str, effect: BeginUiEffect) -> bool:
        """Persist and emit one original client guide effect exactly once."""
        with self.store.lock:
            if key in self.store.state.shown_tutorials:
                return False
            self.store.state.shown_tutorials.append(key)
            self.store.state.shown_tutorials.sort()
            self.store.save()
        self.send_text(f"{op(ServerOpcode.BEGIN_UI_EFFECT)}:{op(effect)}")
        return True

    def _send_original_tutor_text(self, fields: list[str]) -> bool:
        """Encode the AMF3 objects consumed by Nya's TutorProcessor."""
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        if action == 20:
            target_id = self._safe_int(fields[2], -1) if len(fields) > 2 else -1
            target = self._character_info_session(target_id)
            if target is None:
                return False
            online = 1 if target.hub is not None and target.hub.session_for_character(target_id) else 0
            body = bytearray(struct.pack("<B", action))
            body.extend(target._original_character_full_info_payload())
            body.extend(struct.pack("<ii", 0, online))
            self.send_original_packet(ServerOpcode.TUTOR, bytes(body))
            return True

        data: dict[str, Any]
        if action in {1, 2}:
            rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
            people = []
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (4 - len(values)))
                people.append(
                    {
                        "charId": self._safe_int(values[0], 0),
                        "name": values[1],
                        "level": self._safe_int(values[2], 1),
                        "job": self._safe_int(values[3], 300),
                    }
                )
            data = {"tutors" if action == 1 else "students": people}
        elif action in {4, 5}:
            data = {
                "charId": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                "name": fields[3] if len(fields) > 3 else "",
            }
        elif action == 14:
            relations = []
            rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (11 - len(values)))
                relations.append(
                    {
                        "charId": self._safe_int(values[0], 0),
                        "name": values[1],
                        "level": self._safe_int(values[2], 1),
                        "job": self._safe_int(values[3], 300),
                        "face": self._safe_int(values[4], 0),
                        "channelId": self._safe_int(values[5], -1),
                        "gender": self._safe_int(values[6], 0),
                        "type": self._safe_int(values[7], 0),
                        "degree": self._safe_int(values[8], 0),
                        "isCouple": bool(self._safe_int(values[9], 0)),
                        "contactTime": float(self._safe_int(values[10], 0)),
                    }
                )
            data = {"relations": relations}
        elif action == 15:
            values = fields[2:9]
            values.extend(["0"] * (7 - len(values)))
            data = {
                "autoAcceptStudent": self._safe_int(values[0], 0),
                "autoAcceptTutor": self._safe_int(values[1], 0),
                "autoRefuseStudent": self._safe_int(values[2], 2),
                "autoRefuseTutor": self._safe_int(values[3], 2),
                "myExp": self._safe_int(values[4], 0),
                "myFame": self._safe_int(values[5], 0),
                "fame": self._safe_int(values[6], 0),
            }
        elif action == 16:
            values = fields[2:7]
            values.extend(["0"] * (5 - len(values)))
            data = {
                "charId": self._safe_int(values[0], 0),
                "exp": self._safe_int(values[1], 0),
                "fame": self._safe_int(values[2], 0),
                "level": self._safe_int(values[3], 1),
                "name": values[4],
            }
        elif action in {17, 18}:
            rows = fields[2].split("@") if len(fields) > 2 and fields[2] != "-" else []
            people = []
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (4 - len(values)))
                people.append(
                    {
                        "name": values[0],
                        "charId": self._safe_int(values[1], 0),
                        "face": self._safe_int(values[2], 0),
                        "level": self._safe_int(values[3], 1),
                    }
                )
            data = {"tutors" if action == 17 else "students": people}
            data["count"] = self._safe_int(fields[3], len(people)) if len(fields) > 3 else len(people)
        elif action == 19:
            data = {"gains": []}
        elif 1 <= action <= 19:
            data = {}
        else:
            return False
        self.send_original_packet(
            ServerOpcode.TUTOR,
            struct.pack("<B", action) + build_original_object_buffer(data),
        )
        return True

    def _send_original_banghui_text(self, fields: list[str]) -> bool:
        """Translate mature family responses into BanghuiProcessor AMF3 objects."""
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        if action == 3 and len(fields) >= 6:
            rows = [] if fields[5] == "-" else fields[5].split("@")
            families = []
            for row in rows:
                values = row.split("&")
                values.extend(["0"] * (12 - len(values)))
                families.append(
                    {
                        "id": self._safe_int(values[0], 0),
                        "channelId": self._safe_int(values[1], -1),
                        "name": values[2],
                        "leader": values[3],
                        "leaderName": values[3],
                        "leaderId": self._safe_int(values[4], 0),
                        "flagLevel": self._safe_int(values[5], 1),
                        "memberCount": self._safe_int(values[6], 0),
                        "memberLimit": self._safe_int(values[7], 50),
                        "maxMemberCount": self._safe_int(values[7], 50),
                        "levelSum": self._safe_int(values[8], 0),
                        "bossSum": self._safe_int(values[9], 0),
                        "flagStyle": self._safe_int(values[10], 1000),
                        "flagName": values[11],
                    }
                )
            body = struct.pack(
                "<H3i",
                action,
                self._safe_int(fields[2], len(families)),
                self._safe_int(fields[3], len(families)),
                self._safe_int(fields[4], 1),
            ) + build_original_object_buffer(families)
            self.send_original_packet(ServerOpcode.BANGHUI, body)
            return True

        data: Any
        if action == 1 and len(fields) >= 14:
            members = []
            for row in ([] if fields[13] == "-" else fields[13].split("@")):
                values = row.split("&")
                values.extend(["0"] * (6 - len(values)))
                members.append(
                    {
                        "name": values[0],
                        "level": self._safe_int(values[1], 1),
                        "rank": self._safe_int(values[2], 4),
                        "contriValue": self._safe_int(values[3], 0),
                        "weeklyContriValue": self._safe_int(values[4], 0),
                        "leftContriValue": self._safe_int(values[5], 0),
                    }
                )
            data = {
                "banghui": {
                    "id": self._safe_int(fields[2], 0),
                    "name": fields[3],
                    "notice": fields[4],
                    "memberCount": self._safe_int(fields[5], 0),
                    "memberLimit": 50,
                    "maxMemberCount": 50,
                    "leader": fields[6],
                    "levelSum": self._safe_int(fields[7], 0),
                    "bossSum": self._safe_int(fields[8], 0),
                    "createTime": float(self._safe_int(fields[9], 0) * 1000),
                },
                "flag": {
                    "level": self._safe_int(fields[10], 1),
                    "name": fields[11],
                    "style": self._safe_int(fields[12], 1000),
                },
                "members": members,
            }
        elif action == 2:
            data = {
                "result": bool(self._safe_int(fields[2], 0)) if len(fields) > 2 else False,
                "id": self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
            }
        elif action == 4:
            data = {
                "name": fields[2] if len(fields) > 2 else "",
                "level": self._safe_int(fields[3], 1) if len(fields) > 3 else 1,
                "style": self._safe_int(fields[4], 1000) if len(fields) > 4 else 1000,
            }
        elif action == 5 and len(fields) >= 5:
            items = []
            for row in fields[3].split(","):
                item_values = row.split("&", 1)
                item_values.extend(["0", "0"])
                item_id = self._safe_int(item_values[0], 0)
                if item_id > 0:
                    items.append(
                        {
                            "id": item_id,
                            "count": self._safe_int(item_values[1], 0),
                        }
                    )
            members = []
            for row in ([] if fields[4] == "-" else fields[4].split("@")):
                values = row.split("&")
                values.extend(["0"] * (11 - len(values)))
                members.append(
                    {
                        "id": self._safe_int(values[0], 0),
                        "name": values[1],
                        "level": self._safe_int(values[2], 1),
                        "rank": self._safe_int(values[3], 4),
                        "shujiCount": self._safe_int(values[4], 0),
                        "contri": {"money": self._safe_int(values[5], 0)},
                        "weeklyShujiCount": self._safe_int(values[6], 0),
                        "weeklyContri": {"money": self._safe_int(values[7], 0)},
                        "channelId": self._safe_int(values[8], -1),
                        "contriValue": self._safe_int(values[9], 0),
                        "weeklyContriValue": self._safe_int(values[10], 0),
                    }
                )
            data = {
                "contri": {
                    "money": self._safe_int(fields[2], 0),
                    "items": items,
                },
                "members": members,
            }
        elif action == 6:
            members = []
            for row in ([] if len(fields) < 3 or fields[2] == "-" else fields[2].split("@")):
                values = row.split("&")
                values.extend(["0"] * (17 - len(values)))
                members.append(
                    {
                        "id": self._safe_int(values[0], 0),
                        "name": values[1],
                        "level": self._safe_int(values[2], 1),
                        "rank": self._safe_int(values[3], 4),
                        "job": self._safe_int(values[4], 300),
                        "face": self._safe_int(values[5], 0),
                        "gender": self._safe_int(values[6], 0),
                        "shujiCount": self._safe_int(values[7], 0),
                        "contriValue": self._safe_int(values[8], 0),
                        "weeklyContriValue": self._safe_int(values[9], 0),
                        "channelId": self._safe_int(values[10], -1),
                        "nick": values[11],
                        "skillValue": self._safe_int(values[12], 0),
                        "maiValue": self._safe_int(values[13], 0),
                        "chengjiuValue": self._safe_int(values[14], 0),
                        "shengwangValue": self._safe_int(values[15], 0),
                        "bossValue": self._safe_int(values[16], 0),
                    }
                )
            data = members
        elif action in {7, 12, 14}:
            data = {
                "id": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                "name": fields[3] if len(fields) > 3 else "",
            }
        elif action == 8:
            data = {
                "name": fields[2] if len(fields) > 2 else "",
                "id": self._safe_int(fields[3], 0) if len(fields) > 3 else 0,
                "face": self._safe_int(fields[4], 0) if len(fields) > 4 else 0,
                "level": self._safe_int(fields[5], 1) if len(fields) > 5 else 1,
            }
            data["data"] = dict(data)
        elif action == 9:
            data = {"name": fields[2] if len(fields) > 2 else ""}
        elif action in {10, 11, 18, 22}:
            data = {"id": self._safe_int(fields[2], 0) if len(fields) > 2 else 0}
            if len(fields) > 3:
                data["channelId"] = self._safe_int(fields[3], -1)
            if len(fields) > 4:
                data["rank"] = self._safe_int(fields[4], 4)
        elif action == 13:
            data = {"id": self._safe_int(fields[2], 0) if len(fields) > 2 else 0}
        elif action == 15:
            data = {
                "id": self._safe_int(fields[2], 0) if len(fields) > 2 else 0,
                "name": fields[3] if len(fields) > 3 else "",
                "notice": fields[4] if len(fields) > 4 else "",
                "createTime": float(self._safe_int(fields[5], 0) * 1000) if len(fields) > 5 else 0.0,
                "leaderId": self._safe_int(fields[6], 0) if len(fields) > 6 else 0,
                "leaderName": fields[7] if len(fields) > 7 else "",
            }
        elif action == 16:
            data = {
                "leaderName": fields[2] if len(fields) > 2 else "",
                "leaderLevel": self._safe_int(fields[3], 1) if len(fields) > 3 else 1,
                "leaderJob": self._safe_int(fields[4], 300) if len(fields) > 4 else 300,
                "leaderFace": self._safe_int(fields[5], 0) if len(fields) > 5 else 0,
                "name": fields[6] if len(fields) > 6 else "",
                "leaderId": self._safe_int(fields[7], 0) if len(fields) > 7 else 0,
                "id": self._safe_int(fields[8], 0) if len(fields) > 8 else 0,
            }
            data["data"] = dict(data)
        elif action == 17:
            data = {
                "isMoney": bool(self._safe_int(fields[2], 0)) if len(fields) > 2 else False,
                "result": bool(self._safe_int(fields[3], 0)) if len(fields) > 3 else False,
            }
        elif action == 19:
            data = {"result": bool(self._safe_int(fields[2], 0)) if len(fields) > 2 else False}
        elif action == 20:
            data = {"contriValue": self._safe_int(fields[2], 0) if len(fields) > 2 else 0}
        elif action == 21 and len(fields) >= 5:
            # Action 21 is overloaded: client requests check a family name,
            # while server pushes this object to render a player's emblem.
            data = {
                "charId": self._safe_int(fields[2], 0),
                "flagStyle": self._safe_int(fields[3], 0),
                "banghuiName": fields[4],
            }
        elif action == 23:
            data = []
            for row in ([] if len(fields) < 3 or fields[2] == "-" else fields[2].split("@")):
                values = row.split("&")
                values.extend(["0"] * (3 - len(values)))
                data.append(
                    {
                        "itemId": self._safe_int(values[0], 0),
                        "count": self._safe_int(values[1], 0),
                        "price": self._safe_int(values[2], 0),
                    }
                )
        else:
            return False
        self.send_original_packet(
            ServerOpcode.BANGHUI,
            struct.pack("<H", action & 0xFFFF) + build_original_object_buffer(data),
        )
        return True
