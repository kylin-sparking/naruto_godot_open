"""Player combat: skills, damage, buffs and cooldowns.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits CombatMixin."""
from __future__ import annotations

import hashlib
import json
import math
import re
import struct
import time
from datetime import date
from game_data_catalog import (
    EDITOR_RUNTIME,
    EliteAttribute,
    EquipmentAttribute,
    EquipmentPosition,
    FLYING_RAIJIN_INSTANT_SKILL_ID,
    FLYING_RAIJIN_MARK_SKILL_ID,
    FORBIDDEN_SKILL_BALANCE,
    GAME_DATA_CATALOG,
    MULTI_SHADOW_CLONE_SKILL_ID,
    MapId,
    MonsterDefinition,
    PROJECT_SPECIAL_SKILL_BALANCE,
    SHADOW_CLONE_SKILL_ID,
    SIMPLIFIED_TRANSLATION,
    SkillDefinition,
    StatType,
)
from game_entities import InventoryItem, SkillState
from game_rules import EXP_BY_LEVEL, project_special_skill_mp_cost
from protocol import ClientOpcode, ServerOpcode, op, parse_client_packet
from server_support import (
    BOND_SKILL_LEVELS,
    COMBAT_BUFF_TYPE_BY_EFFECT,
    COMBAT_DEBUFF_TYPE_BY_EFFECT,
    COMMON_PROBABILITY_SKILL_IDS,
    CombatBuffType,
    CultivationAttribute,
    CultivationResponseAction,
    DIRECT_CAST_SKILL_IDS,
    FLYING_RAIJIN_INSTANT_CHAIN_WINDOW_SECONDS,
    FlyingRaijinMarkState,
    IZANAGI_DURATION_MS,
    IZANAGI_INVINCIBLE_MS,
    InventoryType,
    JOB_SKILL_IDS,
    KONOHA_ALWAYS_FORBIDDEN_SKILL_IDS,
    KONOHA_LOCATION_RESTRICTED_SKILL_IDS,
    NON_DAMAGE_SKILL_EFFECTS,
    NON_UPGRADABLE_BOND_SKILL_IDS,
    PLAYER_PERIODIC_DAMAGE_EFFECTS,
    PLAYER_PERIODIC_RECOVERY_EFFECTS,
    POLICY_REQUEST,
    POLICY_RESPONSE,
    PVP_DIRECT_DAMAGE_SKILL_IDS,
    PartyState,
    PendingPveSettlement,
    PendingPvpHit,
    PendingWorldSkillEffect,
    PetSpeedField,
    PlayerHitResult,
    ReviveMode,
    SHADOW_CLONE_SKILL_IDS,
    SHIKI_FUJIN_MARK_DURATION_MS,
    ShadowCloneState,
    SkillChangeAction,
    THUNDER_FIREBALL_SKILL_ID,
    WORLD_SKILL_IDS,
    WorldMapState,
    YATA_RESISTANCE_CYCLE,
    YATA_RESISTANCE_NAMES,
    build_original_object_buffer,
)
from typing import Any, Iterable
from world_map import MonsterState

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class CombatMixin:
    def _drain_receive_buffer(self) -> None:
        """Handle policy requests, fragmentation, and multiple AMF3 objects per recv."""
        while self.receive_buffer:
            if len(self.receive_buffer) < len(POLICY_REQUEST) and POLICY_REQUEST.startswith(
                self.receive_buffer
            ):
                return
            if self.receive_buffer.startswith(POLICY_REQUEST):
                terminator = self.receive_buffer.find(b"\0")
                if terminator < 0:
                    return
                del self.receive_buffer[: terminator + 1]
                self.conn.sendall(POLICY_RESPONSE)
                print(
                    f"[tcp] served in-band Flash policy to "
                    f"{self.address[0]}:{self.address[1]}",
                    flush=True,
                )
                continue

            # Length-prefixed packets used here start with zero at these small sizes.
            if len(self.receive_buffer) < 4 and self.receive_buffer[0] == 0:
                return

            prefix_length = self._prefixed_payload_length()
            if prefix_length is not None:
                total_length = 4 + prefix_length
                if len(self.receive_buffer) < total_length:
                    return
                packet = bytes(self.receive_buffer[4:total_length])
                del self.receive_buffer[:total_length]
                self._parse_and_handle(packet)
                continue

            try:
                opcode, read_str, consumed = parse_client_packet(bytes(self.receive_buffer))
            except ValueError as exc:
                if str(exc) == "Truncated AMF3 packet":
                    return
                # A bad leading byte should not poison every later packet in the stream.
                print(f"[recv] discarded byte after parse error: {exc}", flush=True)
                del self.receive_buffer[0]
                continue
            del self.receive_buffer[:consumed]
            self._dispatch(opcode, read_str)

    @staticmethod
    def _player_attack_packet_body(
        *,
        character_id: int,
        skill_id: int,
        skill_level: int,
        x: int,
        y: int,
        players: Iterable[int] = (),
        monsters: Iterable[int] = (),
        stance: int = 0,
        direction: int = 0,
        speed: int = 0,
        attack: int = 0,
        defence: int = 0,
        critical: int = 0,
        evasion: int = 0,
        tag: Any = None,
    ) -> bytes:
        """Encode PlayerAttackInfo exactly as the original Flash client expects."""
        player_ids = tuple(int(value) for value in players)
        monster_ids = tuple(int(value) for value in monsters)
        body = bytearray(
            struct.pack(
                "<5i3b4i",
                int(character_id),
                int(attack),
                int(defence),
                int(critical),
                int(evasion),
                max(-128, min(127, int(stance))),
                max(-128, min(127, int(direction))),
                max(-128, min(127, int(speed))),
                int(skill_id),
                int(skill_level),
                int(x),
                int(y),
            )
        )
        # ServerOpcode.PLAYER_ATTACK is decoded by PlayerAttackInfo.decode(),
        # which reads only players and mobs before the compressed tag object.
        # The client-to-server encoder also carries two hidden-weapon arrays,
        # but mirroring those into a server response shifts the tag and makes
        # every server-authored semantic visual disappear.
        for values in (player_ids, monster_ids):
            body.extend(struct.pack("<i", len(values)))
            for value in values:
                body.extend(struct.pack("<i", value))
        body.extend(build_original_object_buffer(tag))
        return bytes(body)

    def _send_player_attack_info(self, **values: Any) -> None:
        """Send one visual/semantic PlayerAttackInfo in either supported wire mode."""
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.PLAYER_ATTACK,
                self._player_attack_packet_body(**values),
            )
            return
        players = "@".join(str(value) for value in values.get("players", ())) or "-"
        monsters = "@".join(str(value) for value in values.get("monsters", ())) or "-"
        tag = json.dumps(
            values.get("tag"),
            ensure_ascii=False,
            separators=(",", ":"),
        )
        self.send_text(
            f"{op(ServerOpcode.PLAYER_ATTACK)}:{values.get('character_id', 0)}:"
            f"{values.get('attack', 0)}:{values.get('defence', 0)}:"
            f"{values.get('critical', 0)}:{values.get('evasion', 0)}:"
            f"{values.get('stance', 0)}:{values.get('direction', 0)}:"
            f"{values.get('speed', 0)}:{values.get('skill_id', 0)}:"
            f"{values.get('skill_level', 1)}:{values.get('x', 0)}:"
            f"{values.get('y', 0)}:{players}:{monsters}:-:-:{tag}"
        )

    def _broadcast_player_attack_info(self, **values: Any) -> None:
        """Render one server-authored skill phase for the caster and visible peers."""
        self._send_player_attack_info(**values)
        if self.hub is not None:
            for peer in self.hub.visible_peers(self):
                peer._send_player_attack_info(**values)

    def _broadcast_wave_memorial_state(self, active: bool) -> None:
        """Push one line-wide music and bridge-decoration state transition."""
        targets = [self]
        if self.hub is not None:
            with self.hub.lock:
                targets = [
                    session
                    for session in self.hub.sessions_by_character.values()
                    if session.entered_game and session.line_id == self.line_id
                ]
        for session in targets:
            session.last_wave_memorial_music_active = active
            if session.wire_mode == "original":
                session._send_char_config()
            session._send_wave_memorial_corpses(active)

    def _encode_skill_list(self) -> str:
        """Encode persisted skills in CharacterWarpInfo.skillInfoList format."""
        skills = self.store.state.skills.values()
        encoded = "@".join(
            f"{skill.skill_id}&{skill.level}&{skill.master_level}"
            for skill in sorted(skills, key=lambda item: item.skill_id)
        )
        return encoded or "-"

    def _clear_xiuxing_cooldown(self) -> None:
        status = self._xiuxing_status()
        progression = self.store.state.progression
        remaining = status["remaining"]
        full_seconds, full_cost = GAME_DATA_CATALOG.xiuxing_cooldown(
            progression.xiuxing_index
        )
        cost = (
            math.ceil(remaining / full_seconds * full_cost)
            if remaining > 0 and full_seconds > 0
            else 0
        )
        if cost > self.store.state.cash_money:
            self._send_native_server_message(f"元宝不足! 需要{cost}元宝", 5)
            self._send_xiuxing_packet(1, status)
            return
        with self.store.lock:
            self.store.state.cash_money -= cost
            progression.xiuxing_cooldown_until = 0
            self.store.save()
        self.handle_cash_money("")
        self._send_xiuxing_packet(1, self._xiuxing_status())

    def _record_xiulian_damage(
        self,
        monster: MonsterState,
        damage: int,
        category: str = "character",
    ) -> None:
        if (
            not self.xiulian_running
            or monster.object_id != self.XIULIAN_MONSTER_OBJECT_ID
            or damage <= 0
        ):
            return
        self.xiulian_total_damage += damage
        self.xiulian_max_hit = max(self.xiulian_max_hit, damage)
        if category == "an_qi":
            self.xiulian_an_qi_damage += damage
        elif category == "reflect":
            self.xiulian_reflect_damage += damage
        else:
            self.xiulian_character_damage += damage

    def _ensure_bond_skills(self, ring_stage: int) -> None:
        """Grant the ring skills and level-gated bond skills authored by GameData."""
        changed: list[SkillState] = []
        with self.store.lock:
            for skill_id in (3_301, 3_302):
                skill = self.store.state.skills.get(skill_id)
                if skill is None:
                    skill = SkillState(skill_id=skill_id, level=max(1, ring_stage))
                    self.store.state.skills[skill_id] = skill
                    changed.append(skill)
                elif skill.level != max(1, ring_stage):
                    skill.level = max(1, ring_stage)
                    changed.append(skill)
            for skill_id, required_level in BOND_SKILL_LEVELS:
                if self.character.level < required_level:
                    continue
                if skill_id not in self.store.state.skills:
                    skill = SkillState(skill_id=skill_id)
                    self.store.state.skills[skill_id] = skill
                    changed.append(skill)
            if changed:
                self.store.save()
        for skill in changed:
            self._send_skill_update(skill)

    def _remove_bond_skills(self) -> None:
        removed: list[int] = []
        with self.store.lock:
            for skill_id in (3_301, 3_302, 3_303, 3_304, 3_305, 3_306):
                if self.store.state.skills.pop(skill_id, None) is not None:
                    removed.append(skill_id)
            if removed:
                self.store.save()
        for skill_id in removed:
            self._send_skill_update(SkillState(skill_id=skill_id, level=0))

    def _total_skill_level(self) -> int:
        """境界合计：与客户端 `GameSession.total_skill_level` 同口径。

        每门已学忍术 = 基础层 + 勾玉加成（`_equipped_skill_gem_bonus`）+ 世界/职业加成
        （40/39，两条都含八门与灵器/忍具的 specialAttr）。情侣忍术不吃任何加成。
        以前只数基础层 ⇒ 别人头顶的境界图标比本人低一档（本人客户端已含加成）。
        """
        growth = self._growth_attribute_bonuses()
        job_bonus = growth[CultivationAttribute.JOB_SKILL_LEVEL] + (
            self._special_skill_level_bonus(StatType.ADD_JOB_SKILL_LEVEL)
        )
        world_bonus = growth[CultivationAttribute.WORLD_SKILL_LEVEL] + (
            self._special_skill_level_bonus(StatType.ADD_WORLD_SKILL_LEVEL)
        )
        total = 0
        for skill in self.store.state.skills.values():
            total += max(0, skill.level)
            # `Job0.as:371-374 isCoupleSkill` 与 `NON_UPGRADABLE_BOND_SKILL_IDS` 同一组。
            if skill.skill_id in NON_UPGRADABLE_BOND_SKILL_IDS:
                continue
            total += self._equipped_skill_gem_bonus(skill.skill_id)
            if skill.skill_id in WORLD_SKILL_IDS:
                total += world_bonus
            elif skill.skill_id in JOB_SKILL_IDS:
                total += job_bonus
        return total

    def _skill_jingjie_realm(self) -> int:
        total = self._total_skill_level()
        realm = -1
        for threshold in (100, 250, 450, 700, 1_000, 1_400, 1_900):
            if total < threshold:
                break
            realm += 1
        return realm

    def _display_skill_level(self) -> int:
        realm = self._display_realm()
        thresholds = (100, 250, 450, 700, 1_000, 1_400, 1_900)
        return thresholds[realm] if 0 <= realm < len(thresholds) else self._total_skill_level()

    def _broadcast_xielunyan_status(self) -> None:
        if self.hub is None:
            return
        body = struct.pack(
            "<Bii", 3, self.character.character_id, self._display_xielunyan_stage()
        )
        for peer in self.hub.visible_peers(self):
            if peer.entered_game and peer.wire_mode == "original":
                peer.send_original_packet(ServerOpcode.XIELUNYAN_ACTION, body)

    def _skill_level_payload(self) -> str:
        return (
            f"{op(ServerOpcode.UPDATE_CHAR_SKILL_LEVEL)}:"
            f"{self.character.character_id}:{self._display_skill_level()}"
        )

    def _broadcast_display_skill_level(self) -> None:
        if self.hub is None:
            return
        body = struct.pack("<ii", self.character.character_id, self._display_skill_level())
        for peer in self.hub.visible_peers(self):
            if peer.entered_game and peer.wire_mode == "original":
                peer.send_original_packet(ServerOpcode.UPDATE_CHAR_SKILL_LEVEL, body)
        # 文本腿：本工程客户端没有二进制解码，补一条同语义的文本帧。
        self._send_visible(self._skill_level_payload(), include_self=False)

    def _ninja_3v3_rules(self) -> tuple[int, int, int]:
        """Return the authored Nya 3v3 channel, level, and target map."""
        rules = GAME_DATA_CATALOG.war_3v3_rules()
        map_rules = rules.get("map") if isinstance(rules.get("map"), dict) else {}
        target_map_id = self._safe_int(map_rules.get("targetMapId"), 100_030_000)
        # The Nya activity is explicitly authored for public line 3.  Keep the
        # fallback here because older exports omit the top-level channel key.
        required_channel = self._safe_int(rules.get("channel"), 3)
        required_level = self._safe_int(rules.get("requiredLevel"), 60)
        return required_channel, required_level, target_map_id

    def _ninja_3v3_member_data(
        self,
        member: "FakeFlashSession",
        leader_id: int,
    ) -> dict[str, Any]:
        return {
            "charId": int(member.character.character_id),
            "face": int(member._current_character_face()),
            "name": str(member.character.name),
            "level": int(member.character.level),
            "job": int(member.character.job),
            "family": member._war_3v3_family_name(),
            "mapId": int(member.character.map_id),
            "channelId": int(member.line_id),
            "online": bool(member.entered_game),
            "leader": int(member.character.character_id) == int(leader_id),
        }

    def _ninja_3v3_snapshot_data(self) -> dict[str, Any]:
        """Build the complete 2343 snapshot consumed by Ninja3v3Processor."""
        required_channel, required_level, target_map_id = self._ninja_3v3_rules()
        rules = GAME_DATA_CATALOG.war_3v3_rules()
        time_rules = rules.get("time") if isinstance(rules.get("time"), dict) else {}
        waiting_seconds = max(1, self._safe_int(time_rules.get("maxWaitingTime"), 60))
        map_ready = GAME_DATA_CATALOG.get_map(target_map_id) is not None
        party = self.hub.party_for(self.character.character_id) if self.hub else None
        party_sessions = self.hub.party_sessions(party) if party and self.hub else []
        members = [
            self._ninja_3v3_member_data(member, party.leader_id)
            for member in party_sessions
            if member.entered_game
        ]
        queue_state = 1 if party and self.hub and party.party_id in self.hub.ninja_3v3_queue else 0

        other_teams: list[dict[str, Any]] = []
        participant_count = 0
        if self.hub is not None:
            with self.hub.lock:
                online_sessions = [
                    value
                    for value in self.hub.sessions_by_character.values()
                    if value.entered_game
                    and value.line_id == required_channel
                    and value.character.level >= required_level
                ]
                participant_count = len(online_sessions)
                for candidate in self.hub.parties.values():
                    if party is not None and candidate.party_id == party.party_id:
                        continue
                    candidate_sessions = [
                        value
                        for value in self.hub.party_sessions(candidate)
                        if value.entered_game and value.line_id == required_channel
                    ]
                    if not candidate_sessions:
                        continue
                    leader = next(
                        (
                            value
                            for value in candidate_sessions
                            if value.character.character_id == candidate.leader_id
                        ),
                        candidate_sessions[0],
                    )
                    other_teams.append(
                        {
                            "partyId": int(candidate.party_id),
                            "teamName": str(candidate.name),
                            "leaderId": int(candidate.leader_id),
                            "face": int(leader._current_character_face()),
                            "leaderName": str(leader.character.name),
                            "level": int(leader.character.level),
                            "memberCount": len(candidate_sessions),
                            "family": leader._war_3v3_family_name(),
                            "online": True,
                        }
                    )

        today = date.today().isoformat()
        return {
            "enabled": True,
            "open": bool(map_ready),
            "activityRemain": 24 * 60 * 60,
            "seasonRemain": 7 * 24 * 60 * 60,
            "seasonId": today,
            "seasonName": "忍界大战·羁绊对决",
            "seasonBegin": today,
            "seasonEnd": "常驻",
            "dailyTime": "全天开放",
            "registrationOpen": bool(map_ready),
            "registrationRemain": waiting_seconds,
            "registrationTime": "全天开放",
            "requiredChannelId": required_channel,
            "channelEligible": self.line_id == required_channel,
            "requiredLevel": required_level,
            "mapReady": map_ready,
            "participantCount": participant_count,
            "matchCount": len(self.hub.war_3v3_matches) if self.hub else 0,
            "queueState": queue_state,
            "matches": 0,
            "wins": 0,
            "score": 0,
            "teamWins": 0,
            "winStreak": 0,
            "maxWinStreak": 0,
            "claimedMask": 0,
            "partyId": int(party.party_id) if party else 0,
            "teamName": str(party.name) if party else "",
            "leaderId": int(party.leader_id) if party else 0,
            "members": members,
            "otherTeams": other_teams,
            # The current GameData export does not define a separate 2343
            # reward table.  An empty list is an honest state and lets the
            # client render the panel without inventing rewards.
            "rewards": [],
            "teamSize": 3,
            "rewardClaims": [],
            "tournamentLockTime": "未配置",
            "qualifierLocked": False,
        }

    @staticmethod
    def _ninja_3v3_row(values: Iterable[Any], separator: str = "&") -> str:
        return separator.join(str(value).replace(":", "：") for value in values)

    def _send_ninja_3v3_snapshot(self) -> None:
        data = self._ninja_3v3_snapshot_data()
        members = "@".join(
            self._ninja_3v3_row(
                (
                    row["charId"],
                    row["face"],
                    row["name"],
                    row["level"],
                    row["job"],
                    row["family"],
                    row["mapId"],
                    row["channelId"],
                    1 if row["online"] else 0,
                    1 if row["leader"] else 0,
                )
            )
            for row in data["members"]
        ) or "-"
        other_teams = "@".join(
            self._ninja_3v3_row(
                (
                    row["partyId"],
                    row["teamName"],
                    row["leaderId"],
                    row["face"],
                    row["leaderName"],
                    row["level"],
                    row["memberCount"],
                    row["family"],
                    1 if row["online"] else 0,
                )
            )
            for row in data["otherTeams"]
        ) or "-"
        scalars = (
            1 if data["enabled"] else 0,
            1 if data["open"] else 0,
            data["activityRemain"],
            data["seasonRemain"],
            data["seasonId"],
            data["seasonName"],
            data["seasonBegin"],
            data["seasonEnd"],
            data["dailyTime"],
            1 if data["registrationOpen"] else 0,
            data["registrationRemain"],
            data["registrationTime"],
            data["requiredChannelId"],
            1 if data["channelEligible"] else 0,
            data["requiredLevel"],
            1 if data["mapReady"] else 0,
            data["participantCount"],
            data["matchCount"],
            data["queueState"],
            data["matches"],
            data["wins"],
            data["score"],
            data["teamWins"],
            data["winStreak"],
            data["maxWinStreak"],
            data["claimedMask"],
            data["partyId"],
            data["teamName"],
            data["leaderId"],
            len(data["members"]),
            members,
            len(data["otherTeams"]),
            other_teams,
            0,
            data["teamSize"],
            0,
            data["tournamentLockTime"],
            1 if data["qualifierLocked"] else 0,
        )
        self.send_text(
            f"{op(ServerOpcode.NINJA_3V3_ACTION)}:0:"
            + ":".join(str(value).replace(":", "：") for value in scalars)
        )

    def _send_ninja_3v3_queue_state(
        self,
        state: int,
        remain: int = 0,
        message: str = "",
    ) -> None:
        self.send_text(
            f"{op(ServerOpcode.NINJA_3V3_ACTION)}:1:{int(state)}:{max(0, int(remain))}:"
            f"{str(message).replace(':', '：')}"
        )

    def _ninja_3v3_cancel_matching(self) -> None:
        if self.hub is None:
            return
        party = self.hub.party_for(self.character.character_id)
        if party is None:
            self._send_ninja_3v3_queue_state(0, 0, "当前没有匹配队列")
            return
        with self.hub.lock:
            self.hub.ninja_3v3_queue.pop(party.party_id, None)
        self._ninja_3v3_send_snapshot_to_party(party)
        for member in self.hub.party_sessions(party):
            member._send_ninja_3v3_queue_state(0, 0, "已取消匹配")

    def _ninja_3v3_search_players(self, query: str) -> None:
        query = query.strip().lower()
        rows: list[dict[str, Any]] = []
        if self.hub is not None:
            for candidate in self.hub.sessions_by_character.values():
                if query not in candidate.character.name.lower():
                    continue
                candidate_party = self.hub.party_for(candidate.character.character_id)
                rows.append(
                    {
                        "charId": int(candidate.character.character_id),
                        "face": int(candidate._current_character_face()),
                        "name": str(candidate.character.name),
                        "level": int(candidate.character.level),
                        "job": int(candidate.character.job),
                        "family": candidate._war_3v3_family_name(),
                        "online": bool(candidate.entered_game),
                        "channelId": int(candidate.line_id),
                        "inTeam": candidate_party is not None,
                        "self": candidate is self,
                    }
                )
        encoded = "@".join(
            self._ninja_3v3_row(
                (
                    row["charId"], row["face"], row["name"], row["level"],
                    row["job"], row["family"], 1 if row["online"] else 0,
                    row["channelId"], 1 if row["inTeam"] else 0,
                    1 if row["self"] else 0,
                )
            )
            for row in rows
        ) or "-"
        self.send_text(f"{op(ServerOpcode.NINJA_3V3_ACTION)}:10:{len(rows)}:{encoded}")

    def _ninja_3v3_team_data(self, party: PartyState) -> dict[str, Any]:
        sessions = self.hub.party_sessions(party) if self.hub else []
        return {
            "partyId": int(party.party_id),
            "teamName": str(party.name),
            "leaderId": int(party.leader_id),
            "members": [
                self._ninja_3v3_member_data(member, party.leader_id)
                for member in sessions
                if member.entered_game
            ],
        }

    def _ninja_3v3_send_team_detail(self, party: PartyState | None) -> None:
        if party is None:
            return
        data = self._ninja_3v3_team_data(party)
        rows = "@".join(
            self._ninja_3v3_row(
                (
                    row["charId"], row["face"], row["name"], row["level"],
                    row["job"], row["family"], row["mapId"], row["channelId"],
                    1 if row["online"] else 0, 1 if row["leader"] else 0,
                )
            )
            for row in data["members"]
        ) or "-"
        self.send_text(
            f"{op(ServerOpcode.NINJA_3V3_ACTION)}:12:{data['partyId']}:"
            f"{data['teamName'].replace(':', '：')}:{data['leaderId']}:"
            f"{len(data['members'])}:{rows}"
        )

    def handle_ninja_3v3_action(self, read_str: str) -> None:
        """Serve the Nya 2.1.1 2343 panel and its 3-line party gate."""
        fields = self._request_fields(read_str, ClientOpcode.NINJA_3V3_ACTION)
        action = self._safe_int(fields[0], -1) if fields else -1
        if action in {0, 3}:
            self._send_ninja_3v3_snapshot()
            return
        if action == 1:
            self._ninja_3v3_start_matching()
            return
        if action == 2:
            self._ninja_3v3_cancel_matching()
            return
        if action == 9 and len(fields) >= 2 and self.hub is not None:
            name = fields[1].strip()[:20] or f"{self.character.name}战队"
            party = self.hub.create_party(self)
            if party.leader_id == self.character.character_id:
                party.name = name
            self._send_ninja_3v3_snapshot()
            return
        if action == 10:
            self._ninja_3v3_search_players(fields[1] if len(fields) >= 2 else "")
            return
        party = self.hub.party_for(self.character.character_id) if self.hub else None
        if action == 11 and len(fields) >= 2 and party is not None:
            target_id = self._safe_int(fields[1], 0)
            target = self.hub.session_for_character(target_id) if self.hub else None
            if (
                target is None
                or party.leader_id != self.character.character_id
                or len(party.member_ids) >= 3
                or target_id in self.hub.party_by_character
                or target.line_id != self.line_id
            ):
                self._ninja_3v3_party_error("该玩家无法加入当前队伍")
                return
            party.invitations.add(target_id)
            target.send_text(
                f"{op(ServerOpcode.NINJA_3V3_ACTION)}:11:{party.party_id}:"
                f"{party.name}:{self.character.character_id}:{self.character.name}:30"
            )
            return
        if action == 12 and len(fields) >= 2 and self.hub is not None:
            target_party = self.hub.parties.get(self._safe_int(fields[1], 0))
            if target_party and self.character.character_id in target_party.invitations:
                target_party.invitations.discard(self.character.character_id)
                target_party.member_ids.append(self.character.character_id)
                self.hub.party_by_character[self.character.character_id] = target_party.party_id
                self._ninja_3v3_send_snapshot_to_party(target_party)
            return
        if action == 14:
            if party is not None and self.hub is not None:
                removed, sessions = self.hub.remove_from_party(self.character.character_id)
                if removed is not None:
                    for member in sessions:
                        member._send_ninja_3v3_snapshot()
            return
        if action == 15 and len(fields) >= 2 and party is not None and self.hub is not None:
            target_id = self._safe_int(fields[1], 0)
            if party.leader_id == self.character.character_id and target_id in party.member_ids:
                self.hub.remove_from_party(target_id)
                self._ninja_3v3_send_snapshot_to_party(party)
            return
        if action == 16 and party is not None and party.leader_id == self.character.character_id and self.hub is not None:
            _, sessions = self.hub.remove_from_party(self.character.character_id, disband=True)
            for member in sessions:
                member._send_ninja_3v3_snapshot()
            return
        if action == 17 and len(fields) >= 2 and self.hub is not None:
            self._ninja_3v3_send_team_detail(
                self.hub.parties.get(self._safe_int(fields[1], 0))
            )
            return
        if action == 21:
            self.send_text(f"{op(ServerOpcode.NINJA_3V3_ACTION)}:15:常驻赛季:刚刚:0:0:0:-:0:0")
            return
        if action == 22:
            self.send_text(f"{op(ServerOpcode.NINJA_3V3_ACTION)}:16:0:-")
            return
        if action in {4, 5, 6, 7, 8, 13, 18, 19, 20, 23}:
            self._send_ninja_3v3_queue_state(0, 0, "该操作暂不可用")

    def _mark_combat(self) -> None:
        """Reset out-of-combat recovery and cancel meditation after an attack or hit."""
        self.last_combat_at = time.monotonic()
        self._stop_healing(send_state=True)

    def _schedule_combat_save(self, now: float | None = None) -> None:
        """Coalesce hot-path HP/MP/position writes without risking logout data loss."""
        current = time.monotonic() if now is None else now
        if not self.pending_combat_save_at:
            self.pending_combat_save_started_at = current
            self.pending_combat_save_at = current + self.COMBAT_SAVE_DELAY_SECONDS
        else:
            # Keep the first deadline: a burst is written once after 0.2s
            # instead of extending the save on every additional hit.
            self.pending_combat_save_at = min(
                self.pending_combat_save_at,
                current + self.COMBAT_SAVE_DELAY_SECONDS,
            )

    def _accept_combat_packet(
        self,
        phase: str,
        read_str: str,
        now: float | None = None,
    ) -> bool:
        """Drop an exact short-window replay while allowing real rapid skill changes."""
        current = time.monotonic() if now is None else now
        if self.recent_combat_packets:
            self.recent_combat_packets = {
                key: expires_at
                for key, expires_at in self.recent_combat_packets.items()
                if expires_at > current
            }
        normalized = self._strip_timestamp(read_str)
        digest = hashlib.blake2s(
            normalized.encode("utf-8", errors="replace"),
            digest_size=12,
        ).digest()
        key = (phase, digest)
        if self.recent_combat_packets.get(key, 0.0) > current:
            return False
        self.recent_combat_packets[key] = (
            current + self.COMBAT_PACKET_DEDUPE_SECONDS
        )
        return True

    def _validated_cast_origin(
        self,
        claimed_x: int,
        claimed_y: int,
        now: float | None = None,
    ) -> tuple[int, int]:
        """Accept a client cast origin only when it matches recent movement history."""
        current = time.monotonic() if now is None else now
        self._record_position_sample(current)
        maximum_error = self.PLAYER_ATTACK_SYNC_TOLERANCE + 120
        maximum_error_squared = maximum_error**2
        for sampled_at, sample_x, sample_y, map_id, line_id, copy_id in reversed(
            self.position_history
        ):
            if current - sampled_at > self.PVP_REWIND_WINDOW_SECONDS:
                break
            if (
                map_id == self.character.map_id
                and line_id == self.line_id
                and copy_id == self.copy_instance_id
                and (sample_x - claimed_x) ** 2 + (sample_y - claimed_y) ** 2
                <= maximum_error_squared
            ):
                return claimed_x, claimed_y
        return self.x, self.y

    def _is_in_combat(self, now: float | None = None) -> bool:
        """Return whether the configured post-combat recovery delay is still active."""
        current_time = time.monotonic() if now is None else now
        return bool(
            self.last_combat_at
            and current_time - self.last_combat_at < self.OUT_OF_COMBAT_SECONDS
        )

    def _player_skill_resistance(self, attack: SkillDefinition) -> float:
        """Resolve the target player's matching resistance from oppositeSkill."""
        if attack.opposite_skill_id <= 0:
            return 0.0
        state = self.store.state.skills.get(attack.opposite_skill_id)
        if state is None:
            return 0.0
        return self._defence_skill_probability(
            attack.opposite_skill_id,
            self._effective_skill_level(state),
        )

    def _skill_status_triggered(
        self,
        attack: SkillDefinition,
        skill_level: int,
        *,
        player_target: FakeFlashSession | None = None,
        monster_target: MonsterState | None = None,
    ) -> bool:
        """Run Nya's inclusive 0..100 roll after subtracting target resistance."""
        resistance = 0.0
        if player_target is not None:
            resistance = player_target._player_skill_resistance(attack)
        elif monster_target is not None:
            resistance = self._monster_skill_resistance(monster_target, attack)
        effective_probability = attack.trigger_percent(skill_level) - resistance
        return effective_probability >= self.random.randint(0, 100)

    def _tick_world_skill_effects(self, now: float) -> None:
        """Advance shared multi-phase skills even if their caster socket changes."""
        state = self.world_state
        if state is None or not state.pending_skill_effects:
            return
        for pending in tuple(state.pending_skill_effects):
            if pending.due_at > now:
                continue
            caster = (
                self.hub.session_for_character(pending.caster_id)
                if self.hub is not None
                else self
            )
            sender = caster if caster is not None else self
            living_ids = tuple(
                object_id
                for object_id in pending.target_ids
                if object_id in self.monsters and self.monsters[object_id].hp > 0
            )
            if pending.phase == 0:
                # Do not send the native pull packet.  It enters the client's
                # BeatBackEffect control loop and is unsafe for large monster
                # groups.  Damage remains server-authoritative below.
                pending.phase = 1
                pending.due_at = now + 0.65
                continue
            if 1 <= pending.phase <= 3:
                skill_definition = GAME_DATA_CATALOG.get_skill_definition(
                    pending.skill_id
                )
                total_percent = (
                    skill_definition.damage_percent(pending.skill_level)
                    if skill_definition is not None
                    else 360
                )
                phase_percent = max(1, round(total_percent / 3.0))
                for object_id in living_ids:
                    monster = self.monsters.get(object_id)
                    if monster is None or monster.hp <= 0:
                        continue
                    calculated, critical = sender._calculate_player_damage(
                        monster,
                        phase_percent,
                        force_hit=True,
                    )
                    damage = self._monster_damage_amount(monster, calculated)
                    damage = sender._apply_copy_damage_rules(monster, damage)
                    monster.hp -= damage
                    sender._record_world_boss_damage(monster, damage)
                    sender._record_xiulian_damage(monster, damage)
                    self._send_visible(
                        f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{damage}"
                    )
                    self._send_visible(
                        f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                        f"{self._monster_hp_percent(monster)}"
                    )
                    if monster.hp == 0:
                        sender._handle_monster_killed(monster, critical=critical)
                pending.phase += 1
                pending.due_at = now + 0.55
                continue
            # Knock-up is also a BeatBackEffect packet in the Flash client.
            # Leave the final positional effect out of this compatibility
            # path until a non-freezing visual implementation is available.
            state.pending_skill_effects.remove(pending)

    def _refresh_active_skill_buffs(self) -> None:
        """Expire combat Buffs, remove their icons, and restore authoritative stats."""
        now = int(time.time() * 1_000)
        expired = [
            buff_type
            for buff_type, payload in self.store.state.active_skill_buffs.items()
            if self._safe_int(payload.get("expires_at"), 0) <= now
        ]
        if not expired:
            return
        with self.store.lock:
            for buff_type in expired:
                self.store.state.active_skill_buffs.pop(buff_type, None)
            self.store.save()
        self.send_text(
            f"{op(ServerOpcode.CANCEL_BUFF)}:{'@'.join(str(value) for value in expired)}"
        )
        foreign_expired = [
            buff_type
            for buff_type in expired
            if buff_type == op(CombatBuffType.DARKSIGHT)
            or buff_type in {op(value) for value in COMBAT_DEBUFF_TYPE_BY_EFFECT.values()}
        ]
        if foreign_expired:
            self._send_visible(
                f"{op(ServerOpcode.CANCEL_FOREIGN_BUFF)}:"
                f"{self.character.character_id}:"
                f"{'@'.join(str(value) for value in foreign_expired)}",
                include_self=False,
            )
        if self.entered_game:
            self._send_all_stats()

    def _send_active_skill_buffs(self) -> None:
        """Replay persisted combat Buff icons and remaining durations after login."""
        self._refresh_active_skill_buffs()
        now = int(time.time() * 1_000)
        edo_payload = self.store.state.active_skill_buffs.get(
            op(CombatBuffType.SEDUCE)
        )
        if (
            isinstance(edo_payload, dict)
            and edo_payload.get("effect_type") == "edo_control"
            and self._safe_int(edo_payload.get("expires_at"), 0) > now
            and not self.edo_controlled_until
        ):
            self.edo_controlled_until = time.monotonic() + (
                self._safe_int(edo_payload.get("expires_at"), now) - now
            ) / 1_000.0
            self.edo_controller_id = self._safe_int(
                edo_payload.get("source_character_id"),
                0,
            )
            self.edo_next_action_at = time.monotonic()
            self.character.hp = min(self.character.hp, self._current_max_hp())
            self.character.mp = min(self.character.mp, self._current_max_mp())
        rows = [
            "&".join(
                (
                    str(buff_type),
                    format(float(payload.get("value_percent") or 0) / 100.0, ".6g"),
                    str(self._safe_int(payload.get("skill_id"), 0)),
                    str(max(1, self._safe_int(payload.get("skill_level"), 1))),
                    str(max(1, self._safe_int(payload.get("expires_at"), 0) - now)),
                )
            )
            for buff_type, payload in self.store.state.active_skill_buffs.items()
            if self._safe_int(payload.get("expires_at"), 0) > now
        ]
        if rows:
            self.send_text(f"{op(ServerOpcode.GIVE_BUFF)}:{'@'.join(rows)}")
        if self._is_mp_sealed():
            self._send_stats({StatType.MP: self.character.mp})
        if self._is_edo_controlled():
            self._send_edo_state_message(True)

    def _send_active_skill_cooldowns(self) -> None:
        """Replay unexpired server-authoritative skill cooldowns after login."""
        now = int(time.time() * 1_000)
        expired = [
            skill_id
            for skill_id, expires_at in self.store.state.skill_cooldowns.items()
            if int(expires_at or 0) <= now
        ]
        if expired:
            with self.store.lock:
                for skill_id in expired:
                    self.store.state.skill_cooldowns.pop(skill_id, None)
                self.store.request_cooldown_save()
                self.store.save()
        for skill_id, expires_at in sorted(self.store.state.skill_cooldowns.items()):
            remaining_ms = max(0, int(expires_at or 0) - now)
            if remaining_ms:
                self.send_text(
                    f"{op(ServerOpcode.COOLDOWN)}:{skill_id}:{remaining_ms}"
                )

    def _tick_player_skill_statuses(self, now_ms: int) -> None:
        """Settle periodic damage and pet recovery Buffs exactly once per second."""
        damage_due: list[dict[str, int | float | str]] = []
        recovery_due: list[dict[str, int | float | str]] = []
        with self.store.lock:
            for payload in self.store.state.active_skill_buffs.values():
                effect_type = str(payload.get("effect_type") or "")
                if effect_type not in (
                    PLAYER_PERIODIC_DAMAGE_EFFECTS
                    | PLAYER_PERIODIC_RECOVERY_EFFECTS
                ):
                    continue
                if self._safe_int(payload.get("expires_at"), 0) <= now_ms:
                    continue
                next_tick_at = self._safe_int(payload.get("next_tick_at"), 0)
                if next_tick_at <= 0:
                    payload["next_tick_at"] = now_ms + 1_000
                    continue
                if next_tick_at > now_ms:
                    continue
                payload["next_tick_at"] = now_ms + 1_000
                if effect_type in PLAYER_PERIODIC_DAMAGE_EFFECTS:
                    damage_due.append(payload)
                else:
                    recovery_due.append(payload)
            if damage_due or recovery_due:
                self.store.save()
        if self._is_dead():
            return
        total_damage = 0
        for payload in damage_due:
            value = max(0.0, float(payload.get("value_percent") or 0))
            total_damage += max(1, round(self._current_max_hp() * value / 100.0))
        damage = self._cap_damage_with_death_protection(
            min(total_damage, self.character.hp)
        )
        if damage > 0:
            with self.store.lock:
                self.character.hp -= damage
            self._schedule_combat_save()
            self._mark_combat()
            self.send_text(
                f"{op(ServerOpcode.DAMAGE_PLAYER)}:{self.character.character_id}:0:false:"
                f"{damage}:0:0:0:0"
            )
            self._send_stats({StatType.HP: self.character.hp})
            self._send_visible(
                f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
                f"{self._current_max_hp()}:{self.character.hp}"
            )
            if self._is_dead():
                if self._try_izanagi_revive():
                    return
                self._release_global_battle_items("death")
                self._send_player_dead_box()
                return

        hp_rate = sum(
            max(0.0, float(payload.get("value_percent") or 0))
            for payload in recovery_due
            if payload.get("effect_type") == "pet_cure_hp_buff"
        )
        mp_rate = sum(
            max(0.0, float(payload.get("value_percent") or 0))
            for payload in recovery_due
            if payload.get("effect_type") == "pet_cure_mp_buff"
        )
        updates: dict[StatType, int] = {}
        with self.store.lock:
            if hp_rate > 0 and self.character.hp < self._current_max_hp():
                self.character.hp = min(
                    self._current_max_hp(),
                    self.character.hp
                    + max(1, round(self._current_max_hp() * hp_rate / 100.0)),
                )
                updates[StatType.HP] = self.character.hp
            if (
                mp_rate > 0
                and not self._is_mp_sealed()
                and self.character.mp < self._current_max_mp()
            ):
                self.character.mp = min(
                    self._current_max_mp(),
                    self.character.mp
                    + max(1, round(self._current_max_mp() * mp_rate / 100.0)),
                )
                updates[StatType.MP] = self.character.mp
            if updates:
                self.store.save()
        if updates:
            self._send_stats(updates)
        if StatType.HP in updates:
            self._send_visible(
                f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
                f"{self._current_max_hp()}:{self.character.hp}"
            )

    def _system_activity_buff_periods(
        self,
        now_epoch: float | None = None,
    ) -> dict[int, tuple[float, int, int]]:
        """Map original System Buff icons to active server-side activity effects."""
        monster_period, meditation_period = self._double_gain_activity_periods(
            now_epoch
        )
        periods: dict[int, tuple[float, int, int]] = {}
        if monster_period[0]:
            periods[0] = (2.0, monster_period[1], monster_period[2])
        if meditation_period[0]:
            periods[1] = (2.0, meditation_period[1], meditation_period[2])
        return periods

    def _send_system_activity_buffs(
        self,
        *,
        force: bool = False,
        now_epoch: float | None = None,
    ) -> None:
        """Synchronize original double-experience/essence activity Buff icons."""
        active = self._system_activity_buff_periods(now_epoch)
        active_types = set(active)
        for buff_type in sorted(self.visible_system_activity_buffs - active_types):
            self.send_text(
                f"{op(ServerOpcode.SYSTEM_BUF_ACTION)}:1:{buff_type}"
            )
        for buff_type, (value, remaining, duration) in sorted(active.items()):
            if force or buff_type not in self.visible_system_activity_buffs:
                self.send_text(
                    f"{op(ServerOpcode.SYSTEM_BUF_ACTION)}:0:{buff_type}:"
                    f"{format(value, '.6g')}:{remaining}:{duration}"
                )
        self.visible_system_activity_buffs = active_types

    def handle_buff_he_cheng(self, read_str: str) -> None:
        """Consume two selected ingredients and return the authored cooking result."""
        # The native client writes an int action followed by an AMF object with
        # item0/item1 slots.  Keep the older colon form for diagnostic tools,
        # but parse the real JSON object as one unit instead of splitting it on
        # the colons inside the object.
        payload = self._strip_timestamp(read_str)
        prefix = f"{op(ClientOpcode.BUFF_HECHENG)}:"
        if payload.startswith(prefix):
            payload = payload[len(prefix) :]
        raw_action, separator, raw_data = payload.partition(":")
        if not separator or self._safe_int(raw_action, -1) != 1:
            return
        first_slot = 0
        second_slot = 0
        if raw_data.lstrip().startswith("{"):
            try:
                request_data = json.loads(raw_data)
            except (ValueError, json.JSONDecodeError):
                request_data = {}
            if isinstance(request_data, dict):
                first_slot = self._safe_int(request_data.get("item0"), 0)
                second_slot = self._safe_int(request_data.get("item1"), 0)
        else:
            raw_first, slot_separator, raw_second = raw_data.partition(":")
            if slot_separator:
                first_slot = self._safe_int(raw_first, 0)
                second_slot = self._safe_int(raw_second, 0)
        first_item = self.store.state.inventory.get(first_slot)
        second_item = self.store.state.inventory.get(second_slot)
        if (
            first_slot <= 0
            or second_slot <= 0
            or first_slot == second_slot
            or first_item is None
            or second_item is None
            or first_item.quantity <= 0
            or second_item.quantity <= 0
            or first_item.item_id == second_item.item_id
            or first_item.item_id // 10_000 != 1601
            or second_item.item_id // 10_000 != 1601
        ):
            self.send_text(f"{op(ServerOpcode.BUFF_HECHENG)}:2:0")
            return
        money_cost = GAME_DATA_CATALOG.cooking_cost()
        result_item_id = GAME_DATA_CATALOG.cooking_result(
            first_item.item_id,
            second_item.item_id,
        )
        source_slot_will_free = first_item.quantity == 1 or second_item.quantity == 1
        if (
            result_item_id <= 0
            or self.store.state.money < money_cost
            or (
                result_item_id > 0
                and not source_slot_will_free
                and not self._has_inventory_capacity([(result_item_id, 1)])
            )
        ):
            self.send_text(f"{op(ServerOpcode.BUFF_HECHENG)}:2:0")
            return
        with self.store.lock:
            first_changed, first_removed = self._consume_bag_slot(
                first_slot,
                first_item.item_id,
            )
            second_changed, second_removed = self._consume_bag_slot(
                second_slot,
                second_item.item_id,
            )
            if first_changed is None or second_changed is None:
                return
            self.store.state.money -= money_cost
            result_item = None
            if result_item_id > 0:
                result_item, _ = self._add_inventory_item(result_item_id, 1)
            self.store.save()
        for changed, removed in (
            (first_changed, first_removed),
            (second_changed, second_removed),
        ):
            if removed:
                self._send_inventory_clear(changed.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(changed, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        if result_item is not None:
            self._send_inventory_add(result_item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.BUFF_HECHENG)}:2:{result_item_id}")

    def _combat_power_score(self) -> int:
        """Return one stable server-side score for current-map ordering."""
        return (
            self._current_attack() * 5
            + self._current_defence() * 3
            + self._current_critical() * 2
            + self._current_evasion() * 2
            + self._current_max_hp()
            + self._current_max_mp()
            + self.character.level * 100
        )

    def _broadcast_dynamic_info(self, message: str) -> None:
        """Publish the client's built-in green dynamic notice to every player."""
        safe_message = message.replace(":", "：")
        payload = (
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:1024:{safe_message}:系统:"
            f"0:0:-::0:0:0"
        )
        self.send_text(payload)
        if self.hub is not None:
            self.hub.broadcast_world(self, payload)

    def _broadcast_rare_event(
        self,
        message: str,
        *,
        highlights: Iterable[str] = (),
        colored_values: Iterable[tuple[str, str]] = (),
        action_link: tuple[str, str] | None = None,
    ) -> None:
        """Stack one native colored rare-event line at the top of every client."""
        highlights = tuple(highlights)
        simplified = message.translate(SIMPLIFIED_TRANSLATION)
        if simplified.startswith("[系统]"):
            simplified = simplified[len("[系统]") :]
        safe_message = simplified.replace(":", "：")
        comprehensive_text = safe_message
        top_message = self._rare_event_markup(
            safe_message,
            highlights,
            colored_values,
            action_link,
        )
        comprehensive_message = self._rare_event_markup(
            comprehensive_text,
            highlights,
            colored_values,
        )
        payload = (
            # [JH] is the original switch from the white marquee to the static
            # NoticeMidWindow, which stacks up to three independently fading lines.
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:1:[JH]{top_message}:系统:"
            f"0:0:-::0:0:0"
        )
        # [JH] is a PUB_NOTICE-only switch.  The comprehensive chat renderer
        # does not consume it, so construct that payload independently.
        comprehensive_payload = (
            f"{op(ServerOpcode.CHAT_MESSAGE)}:1:4:{comprehensive_message}:系统:"
            f"0:0:-::0:0:0"
        )
        self.send_text(comprehensive_payload)
        self.send_text(payload)
        if self.hub is not None:
            self.hub.broadcast_world(self, comprehensive_payload)
            self.hub.broadcast_world(self, payload)

    def _broadcast_rare_reward(
        self,
        source_name: str,
        reward_name: str,
        quantity: int,
        *,
        source_kind: str,
    ) -> None:
        message, highlights, colored_values = self._rare_reward_announcement(
            source_name,
            reward_name,
            quantity,
            source_kind=source_kind,
        )
        self._broadcast_rare_event(
            message,
            highlights=highlights,
            colored_values=colored_values,
        )

    def _settle_due_pve_attacks(self, now: float | None = None) -> None:
        """Apply a bounded batch of queued PVE casts on the runtime thread."""
        current = time.monotonic() if now is None else now
        due: list[PendingPveSettlement] = []
        with self.combat_lock:
            while (
                self.pending_pve_settlements
                and len(due) < self.PVE_SETTLEMENT_BATCH_SIZE
                and self.pending_pve_settlements[0].due_at <= current
            ):
                due.append(self.pending_pve_settlements.popleft())
        for pending in due:
            try:
                if self.hub is not None:
                    with self.hub.lock:
                        self._apply_attack(pending.read_str)
                else:
                    self._apply_attack(pending.read_str)
            finally:
                with self.combat_lock:
                    self.pending_pve_settlement_cast_ids.discard(pending.cast_id)

    def handle_attack(self, read_str: str) -> None:
        """Process one impact phase and release any unacknowledged replay guard."""
        if self._is_edo_controlled():
            return
        is_pet_attack = self._is_pet_mob_attack(read_str)
        if not is_pet_attack and read_str.startswith(
                f"{op(ClientOpcode.CLOSE_RANGE_ATTACK)}:"):
            # 把**普攻**这一条转给视野内的同伴，用来演"那个人挥了一拳"。
            # 依据：原版客户端注册了 handleCloseRangeAttackPacket / handleRangedAttackPacket
            # （`AllInOneProcessor.as:183`）⇒ 原版服务端本来就把这条转给同伴，否则旁观者
            # 只看到打在身上的特效、看不到出手的人（用户 2026-10-14 报的第二条的一半）。
            # 只转 40：**技能不在这条上转** —— 1328 授权帧已经带了 stance 并且
            # `handle_player_attack_announce` 末尾已经 `_send_visible(..., include_self=False)`
            # 转发过一次，再转 42 会让旁观者看同一招演两遍。
            # 放在所有校验之前：这一条只承载"他在打"这件事，伤害结算照旧走各自的回包。
            self._send_visible(read_str, include_self=False)
        skill_id = self._attack_skill_id(read_str)
        if (
            not is_pet_attack
            and not read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:")
            and self._consume_server_settled_pve_impact(skill_id)
        ):
            return
        if (
            not is_pet_attack
            and self.announced_skill_replay_acks.get(skill_id, 0.0)
            <= time.monotonic()
        ):
            # Some Nya skills arrive only as one of the four AttackInfo packet
            # families. A preceding PLAYER_ATTACK already received its own ack;
            # an impact-only cast still needs one or the client locks all skills
            # after fired_not_replay_count exceeds three.
            self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:{skill_id}")
        if (
            not is_pet_attack
            and skill_id > 0
            and self._is_mp_sealed()
        ):
            self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:{skill_id}")
            return
        if not is_pet_attack and self._has_active_skill_buff(CombatBuffType.STUN):
            self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:{skill_id}")
            return
        phase = "pet-impact" if is_pet_attack else "impact"
        if (
            skill_id != FLYING_RAIJIN_MARK_SKILL_ID
            and not self._accept_combat_packet(phase, read_str)
        ):
            return
        if self.hub is not None:
            with self.hub.lock:
                if is_pet_attack:
                    self._apply_pet_mob_attack(read_str)
                else:
                    self._apply_attack(read_str)
        else:
            if is_pet_attack:
                self._apply_pet_mob_attack(read_str)
            else:
                self._apply_attack(read_str)

    def _reset_client_skill_replay_guard(self) -> None:
        """Clear stale native cast counters left behind by an in-place reconnect."""
        # SkillHandler blocks new casts once fired_not_replay_count exceeds 3.
        # A channel reconnect can preserve that ActionScript singleton, so a
        # fresh server session must drain every possible blocked count.
        for _ in range(4):
            self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:0")

    def _acknowledge_announced_skill(self, skill_id: int) -> None:
        """Release one PLAYER_ATTACK guard and mark its later impact as acknowledged."""
        self.send_text(f"{op(ServerOpcode.SKILL_BACK)}:{skill_id}")
        self.announced_skill_replay_acks[skill_id] = (
            time.monotonic() + self.COMBAT_CAST_WINDOW_SECONDS
        )

    def _konoha_combat_event_active(self) -> bool:
        """Allow village combat only while an authored event or flag match is live."""
        if self.war_3v3_match_id > 0:
            return True
        if self.world_state is None:
            return False
        return any(
            bool(object_ids)
            and (
                event_key == "primary-world-boss"
                or event_key.startswith("boss-wang:")
                or event_key.startswith("monster-event:")
            )
            for event_key, object_ids in self.world_state.scheduled_object_ids.items()
        )

    def _skill_location_denial_reason(self, skill_id: int) -> str:
        """Return the village-only denial without consuming resources or cooldown."""
        if (
            self.character.map_id != op(MapId.KONOHA_VILLAGE)
            or skill_id not in KONOHA_LOCATION_RESTRICTED_SKILL_IDS
        ):
            return ""
        if skill_id in KONOHA_ALWAYS_FORBIDDEN_SKILL_IDS:
            return "外道魔像和地爆天星在木叶村无法释放。"
        if self._konoha_combat_event_active():
            return ""
        return (
            "木叶村非战斗区域，当前仅Boss事件、入侵事件或夺旗战期间"
            "可释放该忍术。"
        )

    def _reject_skill_for_current_location(
        self,
        skill_id: int,
        *,
        acknowledge: bool = True,
    ) -> bool:
        """Cancel one disallowed cast and restore the native client's local state."""
        reason = self._skill_location_denial_reason(skill_id)
        if not reason:
            return False
        if (
            not acknowledge
            and self.announced_skill_replay_acks.get(skill_id, 0.0)
            > time.monotonic()
        ):
            # The rejected PLAYER_ATTACK can still be followed by its client-owned
            # impact packet. Suppress that late phase without repeating the notice.
            return True
        if acknowledge:
            self._acknowledge_announced_skill(skill_id)
        remaining = max(
            0,
            self.store.state.skill_cooldowns.get(skill_id, 0)
            - int(time.time() * 1_000),
        )
        self.send_text(f"{op(ServerOpcode.COOLDOWN)}:{skill_id}:{remaining}")
        self._send_stats(
            {
                StatType.MP: self.character.mp,
                StatType.ZQ: self.character.zq,
            }
        )
        self._send_character_notice(reason)
        return True

    def handle_player_attack_announce(self, read_str: str) -> None:
        """Relay a validated PVP animation and authorize each selected target's damage reply."""
        if self._is_edo_controlled():
            return
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
        if len(fields) >= 13:
            claimed_attacker = self._safe_int(
                fields[0],
                self.character.character_id,
            )
            if claimed_attacker != self.character.character_id:
                return
            # PlayerAttackInfo stores skillId before skillLevel. Reading index 9
            # treats the level as an ID and prevents native self-buffs from casting.
            skill_id = self._safe_int(fields[8], 0)
            skill_definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
            if self._reject_skill_for_current_location(skill_id):
                return
            if skill_id > 0 and self._is_mp_sealed():
                self._acknowledge_announced_skill(skill_id)
                return
            if self._has_active_skill_buff(CombatBuffType.STUN):
                self._acknowledge_announced_skill(skill_id)
                return
            if (
                skill_id != FLYING_RAIJIN_MARK_SKILL_ID
                and not self._accept_combat_packet("announce", read_str)
            ):
                self._acknowledge_announced_skill(skill_id)
                return
            now = time.monotonic()
            skill_state = self.store.state.skills.get(skill_id)
            skill_level = (
                self._effective_skill_level(skill_state)
                if skill_state is not None and skill_definition is not None
                else max(1, self._safe_int(fields[9], 1))
            )
            claimed_x = self._safe_int(fields[10], self.x)
            claimed_y = self._safe_int(fields[11], self.y)
            cast_x, cast_y = self._validated_cast_origin(
                claimed_x,
                claimed_y,
                now,
            )
            maximum_distance = (
                skill_definition.effect_range(skill_level)
                if isinstance(skill_definition, SkillDefinition)
                else self.PLAYER_ATTACK_DISTANCE
            ) + self.PLAYER_ATTACK_SYNC_TOLERANCE
            selected_ids = {
                self._safe_int(value, 0)
                for value in fields[12].split("@")
                if value and value != "-"
            }
            hostile_player_ids: list[int] = []
            if self.hub is not None:
                for character_id in selected_ids:
                    candidate = self.hub.session_for_character(character_id)
                    if candidate is not None and self._can_attack_player(candidate):
                        hostile_player_ids.append(character_id)
            selected_monster_ids: list[int] = []
            if len(fields) > 13:
                selected_monster_ids = [
                    self._safe_int(value, 0)
                    for value in fields[13].split("@")
                    if value and value != "-"
                ]
            # Shadow-clone AI follows the caster's current combat target. A
            # player target is remembered only while it is genuinely hostile;
            # attacking a monster replaces any stale player lock.
            if hostile_player_ids:
                self.last_combat_target_character_id = hostile_player_ids[0]
                self.last_combat_target_monster_id = 0
            elif selected_monster_ids:
                self.last_combat_target_character_id = 0
                self.last_combat_target_monster_id = selected_monster_ids[0]
            self._remember_monster_attack_claims(fields)
            if skill_id == 4_009:
                selected_players = {
                    self._safe_int(value, 0)
                    for value in fields[12].split("@")
                    if value and value != "-"
                }
                selected_monsters = {
                    self._safe_int(value, -1)
                    for value in fields[13].split("@")
                    if value and value != "-"
                } if len(fields) > 13 else set()
                has_monster_target = False
                for object_id in selected_monsters:
                    monster = self.monsters.get(object_id)
                    if monster is None or monster.hp <= 0:
                        continue
                    monster_x, monster_y = self._monster_render_position(monster)
                    if (
                        (monster_x - cast_x) ** 2 + (monster_y - cast_y) ** 2
                        <= maximum_distance**2
                    ):
                        has_monster_target = True
                        break
                has_player_target = False
                if self.hub is not None:
                    has_player_target = any(
                        target is not None
                        and self._can_attack_player(target)
                        and self._pvp_target_position_at_cast(
                            target,
                            cast_x,
                            cast_y,
                            maximum_distance,
                            now,
                        )
                        is not None
                        for target_id in selected_players
                        if (target := self.hub.session_for_character(target_id)) is not None
                    )
                if not has_monster_target and not has_player_target:
                    # Release the native replay guard without replaying the cast.
                    # Shenluo Tianzheng is an attack, not a free-standing map effect.
                    self._acknowledge_announced_skill(skill_id)
                    return
            if (
                skill_definition is not None
                and (
                    (
                        skill_definition.target_type in {2, 3}
                        and skill_definition.effect_type in COMBAT_BUFF_TYPE_BY_EFFECT
                    )
                    or skill_definition.effect_type in NON_DAMAGE_SKILL_EFFECTS
                    or (
                        skill_id in DIRECT_CAST_SKILL_IDS
                        and not (
                            skill_id in PVP_DIRECT_DAMAGE_SKILL_IDS
                            and selected_ids
                        )
                    )
                )
            ):
                self._acknowledge_announced_skill(skill_id)
                self.handle_attack(read_str)
                # The client now owns the authored 4010/4011 frame resources;
                # relay the cast to visible peers, but never send the unsafe
                # pull/knock-up semantic packets that used to freeze BeatBackEffect.
                self._send_visible(
                    self._strip_timestamp(read_str),
                    include_self=False,
                )
                return
            # The native client increments fired_not_replay_count when it sends
            # PLAYER_ATTACK.  Waiting for MOB_ATTACK to acknowledge the cast can
            # deadlock skills that miss, have no target, or never emit an impact
            # packet.  Release the guard as soon as the validated cast arrives.
            self._acknowledge_announced_skill(skill_id)
            settled_monster_attack = (
                self._settle_announced_monster_attack(read_str, skill_id)
                if selected_monster_ids
                else False
            )
            accepted_player_attack = settled_monster_attack
            if self.hub is not None:
                expires_at = now + self.COMBAT_CAST_WINDOW_SECONDS
                authorized_targets: list[
                    tuple[FakeFlashSession, int, int]
                ] = []
                authorized_clones: list[
                    tuple[FakeFlashSession, ShadowCloneState]
                ] = []
                denial_reason = ""
                for target_id in selected_ids:
                    target = self.hub.session_for_character(target_id)
                    if target is None:
                        resolved_clone = self.hub.visible_shadow_clone(
                            self,
                            target_id,
                        )
                        if resolved_clone is None:
                            continue
                        owner, clone = resolved_clone
                        if not self._can_attack_player(owner):
                            denial_reason = (
                                denial_reason
                                or self._ordinary_pvp_denial_reason(owner)
                            )
                            continue
                        if (
                            (clone.x - cast_x) ** 2
                            + (clone.y - cast_y) ** 2
                            > maximum_distance**2
                        ):
                            continue
                        authorized_clones.append((owner, clone))
                        continue
                    if not self._can_attack_player(target):
                        denial_reason = denial_reason or self._ordinary_pvp_denial_reason(
                            target
                        )
                        continue
                    target_position = self._pvp_target_position_at_cast(
                        target,
                        cast_x,
                        cast_y,
                        maximum_distance,
                        now,
                    )
                    if target_position is None:
                        continue
                    target_x, target_y = target_position
                    authorized_targets.append((target, target_x, target_y))
                if (
                    (authorized_targets or authorized_clones)
                    and skill_id > 0
                    and (
                        skill_state is None
                        or skill_definition is None
                        or not self._consume_skill_cast(
                            skill_state,
                            skill_definition,
                        )
                    )
                ):
                    authorized_targets = []
                    authorized_clones = []
                if (
                    (authorized_targets or authorized_clones)
                    and skill_id > 0
                    and (
                        (
                            len(fields) > 13
                            and fields[13] not in {"", "-"}
                        )
                        or skill_id in PVP_DIRECT_DAMAGE_SKILL_IDS
                    )
                ):
                    casts = [
                        value
                        for value in self.preconsumed_skill_casts.get(skill_id, ())
                        if value > now
                    ]
                    casts.append(expires_at)
                    self.preconsumed_skill_casts[skill_id] = casts[-4:]
                for target, target_x, target_y in authorized_targets:
                    with target.combat_lock:
                        pending = [
                            value
                            for value in target.pending_pvp_hits.get(
                                self.character.character_id,
                                (),
                            )
                            if value.expires_at > now
                        ]
                        pending.append(
                            PendingPvpHit(
                                skill_id=skill_id,
                                skill_level=skill_level,
                                created_at=now,
                                expires_at=expires_at,
                                server_settle_at=now + (
                                    self.PVP_CLIENT_HIT_SETTLE_SECONDS
                                    if (
                                        isinstance(skill_definition, SkillDefinition)
                                        and skill_definition.client_hit_trigger
                                    )
                                    else self.PVP_SERVER_SETTLE_SECONDS
                                ),
                                attacker_x=cast_x,
                                attacker_y=cast_y,
                                target_x=target_x,
                                target_y=target_y,
                                map_id=self.character.map_id,
                                line_id=self.line_id,
                                copy_instance_id=self.copy_instance_id,
                            )
                        )
                        target.pending_pvp_hits[
                            self.character.character_id
                        ] = pending[-8:]
                for owner, clone in authorized_clones:
                    self._apply_player_damage_to_shadow_clone(
                        owner,
                        clone,
                        skill_definition,
                        skill_level,
                    )
                authorized = bool(authorized_targets or authorized_clones)
                accepted_player_attack = accepted_player_attack or authorized
                if authorized and skill_id in PVP_DIRECT_DAMAGE_SKILL_IDS:
                    self.handle_attack(read_str)
                if denial_reason:
                    self._send_character_notice(denial_reason)
                if accepted_player_attack and (
                    skill_id <= 0
                    or (
                        skill_definition is not None
                        and skill_id in self.store.state.skills
                    )
                ):
                    # Reveal before relaying the attack animation so observers can
                    # actually render the character's first offensive action.
                    self._cancel_dark_sight_for_attack()
                # The original client renders its own cast before sending
                # PLAYER_ATTACK. Official captures never echo opcode 1328 back
                # to that same character, including fireLocal=0 skills. Only
                # peers should receive the animation packet; self-replay makes
                # one key press execute the visible cast twice.
                if (authorized or not selected_ids) and skill_id != 4_010:
                    self._send_visible(
                        self._strip_timestamp(read_str),
                        include_self=False,
                    )
                elif any(
                    self._safe_int(value, -1) in self.monsters
                    for value in (fields[13].split("@") if len(fields) > 13 else ())
                ):
                    self._send_visible(
                        self._strip_timestamp(read_str),
                        include_self=False,
                    )
            if accepted_player_attack and (
                skill_id <= 0
                or (
                    skill_definition is not None
                    and skill_id in self.store.state.skills
                )
            ):
                self._cancel_dark_sight_for_attack()
        self._apply_an_qi_damage(read_str)

    def handle_player_damage(self, read_str: str) -> None:
        """Apply one client-confirmed PVP impact using server-owned combat stats."""
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_DAMAGE)
        if len(fields) < 7:
            return
        attacker_id = self._safe_int(fields[0], -1)
        skill_id = self._safe_int(fields[3], -1)
        skill_level = max(0, self._safe_int(fields[4], 0))
        if attacker_id <= 0 or skill_id < 0:
            return
        skill_trigger = False
        direction = max(-1, min(1, self._safe_int(fields[6], 0)))
        if self.hub is None:
            self.send_text(
                f"{op(ServerOpcode.PLAYER_DAMAGE_PLAYER)}:{self.character.character_id}:"
                f"{attacker_id}:0:0:{skill_id}:{skill_level}:"
                f"{'true' if skill_trigger else 'false'}:{direction}"
            )
            return
        attacker = self.hub.session_for_character(attacker_id)
        now = time.monotonic()
        with self.combat_lock:
            pending_hits = [
                pending
                for pending in self.pending_pvp_hits.get(attacker_id, ())
                if pending.expires_at > now
            ]
            pending_hit = next(
                (
                    pending
                    for pending in pending_hits
                    if pending.skill_id == skill_id
                ),
                None,
            )
            if pending_hit is not None:
                pending_hits.remove(pending_hit)
            if pending_hits:
                self.pending_pvp_hits[attacker_id] = pending_hits
            else:
                self.pending_pvp_hits.pop(attacker_id, None)
        if (
            attacker is None
            or pending_hit is None
            or pending_hit.map_id != self.character.map_id
            or pending_hit.line_id != self.line_id
            or pending_hit.copy_instance_id != self.copy_instance_id
            or pending_hit.map_id != attacker.character.map_id
            or pending_hit.line_id != attacker.line_id
            or pending_hit.copy_instance_id != attacker.copy_instance_id
            or not attacker._can_attack_player(self)
            or self._is_dead()
        ):
            return
        skill_state = attacker.store.state.skills.get(skill_id)
        skill_definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
        authoritative_skill_level = (
            attacker._effective_skill_level(skill_state)
            if skill_state is not None and skill_definition is not None
            else max(1, pending_hit.skill_level)
        )
        critical = attacker._roll_combat_rate(attacker._current_critical())
        ignored_defence = min(
            100,
            max(0, attacker._current_ignore_defence()),
        )
        effective_defence = round(
            self._current_defence() * (100 - ignored_defence) / 100.0
        )
        raw_damage = round(
            attacker._current_attack()
            * attacker.MONSTER_DAMAGE_REDUCTION_BASE
            / (
                attacker.MONSTER_DAMAGE_REDUCTION_BASE
                + max(0, effective_defence)
            )
        )
        if skill_definition is not None:
            raw_damage = round(
                raw_damage
                * skill_definition.damage_percent(authoritative_skill_level)
                / 100
            )
        if critical:
            raw_damage *= attacker.CRITICAL_DAMAGE_MULTIPLIER
            critical_reduction = min(
                100,
                max(0, self._passive_skill_effect_value("damage_reduce_for_bsk")),
            )
            raw_damage = round(raw_damage * (100 - critical_reduction) / 100)
        damage_reduction = min(100, max(0, self._current_damage_reduce()))
        raw_damage = round(raw_damage * (100 - damage_reduction) / 100.0)
        yata_reduction = self._yata_mirror_resistance_percent(skill_definition)
        raw_damage = round(raw_damage * (100 - yata_reduction) / 100.0)
        damage = (
            0
            if self._is_damage_invincible()
            else self._cap_damage_with_death_protection(
                min(max(1, raw_damage), self.character.hp)
            )
        )
        with self.store.lock:
            self.character.hp -= damage
        self._schedule_combat_save(now)
        if (
            damage > 0
            and skill_definition is not None
            and skill_definition.skill_id == 4_008
        ):
            self._apply_timed_skill_buff(
                buff_type=CombatBuffType.SEAL,
                skill_id=4_008,
                skill_level=authoritative_skill_level,
                value_percent=0,
                duration_ms=SHIKI_FUJIN_MARK_DURATION_MS,
                effect_type="shiki_fujin_mark",
                source_character_id=attacker.character.character_id,
            )
            attacker._apply_shiki_fujin_recoil(damage)
        reflected_damage = self._apply_pvp_damage_reflect(attacker, damage)
        triggered_knockback = attacker._triggered_knockback_passive(skill_definition)
        if damage > 0 and triggered_knockback is not None:
            passive_definition, passive_level = triggered_knockback
            skill_trigger = attacker._skill_status_triggered(
                passive_definition,
                passive_level,
                player_target=self,
            )
        if (
            skill_definition is not None
            and skill_definition.effect_type in COMBAT_DEBUFF_TYPE_BY_EFFECT
        ):
            skill_trigger = self._apply_player_skill_status(
                skill_definition,
                authoritative_skill_level,
                source_character_id=attacker.character.character_id,
            )
        elif (
            damage > 0
            and skill_definition is not None
            and (
                skill_definition.effect_type == "knock_back"
                or skill_definition.skill_id == THUNDER_FIREBALL_SKILL_ID
            )
        ):
            skill_trigger = (
                True
                if skill_definition.skill_id == THUNDER_FIREBALL_SKILL_ID
                else self._skill_status_triggered(
                    skill_definition,
                    authoritative_skill_level,
                    player_target=self,
                )
            )
        if (
            damage > 0
            and skill_definition is not None
            and skill_definition.effect_type == "suck_hp"
            and self._skill_status_triggered(
                skill_definition,
                authoritative_skill_level,
                player_target=self,
            )
        ):
            skill_trigger = True
            recovered = round(
                damage
                * max(0.0, skill_definition.effect_value(authoritative_skill_level))
                / 100.0
            )
            if recovered > 0:
                with attacker.store.lock:
                    attacker.character.hp = min(
                        attacker._current_max_hp(),
                        attacker.character.hp + recovered,
                    )
                attacker._schedule_combat_save(now)
                attacker._send_stats({StatType.HP: attacker.character.hp})
        attacker._mark_combat()
        self._mark_combat()
        self.last_pvp_damage_at = time.monotonic()
        if (
            damage > 0
            and (
                (
                    skill_definition is not None
                    and (
                        skill_definition.effect_type == "knock_back"
                        or skill_definition.skill_id == THUNDER_FIREBALL_SKILL_ID
                    )
                )
                or triggered_knockback is not None
            )
            and skill_trigger
            and not self._is_dead()
        ):
            direction = self._apply_shinra_player_knockback(
                attacker,
                (
                    triggered_knockback[1]
                    if triggered_knockback is not None
                    else authoritative_skill_level
                ),
                pending_hit.attacker_x,
                normal_knockback=triggered_knockback is not None,
                distance_pixels=(
                    200 + 10 * max(1, authoritative_skill_level)
                    if skill_definition is not None
                    and skill_definition.skill_id == THUNDER_FIREBALL_SKILL_ID
                    else None
                ),
            )
        payload = (
            f"{op(ServerOpcode.PLAYER_DAMAGE_PLAYER)}:{attacker_id}:{damage}:"
            f"{int(critical)}:{skill_id}:{skill_level}:"
            f"{'true' if skill_trigger else 'false'}:{direction}:"
            f"{self.character.character_id}"
        )
        self._send_visible(payload)
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{self.character.character_id}:"
            f"{self._current_max_hp()}:{self.character.hp}"
        )
        self._send_stats({StatType.HP: self.character.hp})
        if self._is_dead() and self._try_izanagi_revive():
            return
        if reflected_damage > 0 and attacker._is_dead():
            if not attacker._try_izanagi_revive():
                attacker._release_global_battle_items("death")
                attacker._send_player_dead_box()
        if self._is_dead():
            self._release_global_battle_items("death")
            self._send_visible(
                f"{op(ServerOpcode.OPEN_PVP_ACTION)}:4:"
                f"{self.character.character_id}"
            )
            attacker._record_bounty_player_kill(self)
        if (
            self._is_dead()
            and attacker.war_battle_active
            and self.war_battle_active
            and attacker.war_battle_channel == self.war_battle_channel
            and attacker.war_battle_team in (0, 1)
            and self.war_battle_team in (0, 1)
            and attacker.war_battle_team != self.war_battle_team
        ):
            attacker._record_war_battle_kill(self)
            return
        if (
            self._is_dead()
            and attacker.war_3v3_match_id > 0
            and attacker.war_3v3_match_id == self.war_3v3_match_id
            and attacker.war_3v3_team in (0, 1)
            and self.war_3v3_team in (0, 1)
            and attacker.war_3v3_team != self.war_3v3_team
        ):
            attacker._record_war_3v3_kill(self)
            return
        if (
            self._is_dead()
            and attacker.chunin_active
            and self.chunin_active
            and attacker.copy_instance_id == self.copy_instance_id
        ):
            self._record_chunin_defeat(attacker)
            return
        if (
            self._is_dead()
            and attacker.scheduled_warfield_section == "warfield"
            and self.scheduled_warfield_section == "warfield"
            and attacker.character.map_id == 501_000_000
            and self.character.map_id == 501_000_000
        ):
            with self.store.lock:
                self.character.hp = self._current_max_hp()
                self.character.mp = self._current_max_mp()
                self.store.save()
            self._clear_revive_state()
            self._warp_to_map(501_000_000)
            self._send_stats({StatType.HP: self.character.hp, StatType.MP: self.character.mp})
            return
        if (
            self._is_dead()
            and attacker.muye_battle_team in (1, 2)
            and self.muye_battle_team in (1, 2)
            and attacker.muye_battle_team != self.muye_battle_team
        ):
            with attacker.store.lock:
                attacker.character.fame += 1
                attacker.store.save()
            attacker._record_muye_battle_kill(self)
            self._send_player_dead_box()
            return
        if (
            self._is_dead()
            and attacker.local_pk_opponent_id == self.character.character_id
            and self.local_pk_opponent_id == attacker.character.character_id
        ):
            attacker._finish_local_pk_battle(self)
            return
        if self._is_dead():
            if (
                attacker._same_party_as(self)
                or attacker.character.level < attacker.PVP_MIN_LEVEL
                or self.character.level < attacker.PVP_MIN_LEVEL
            ):
                self._send_player_dead_box(attacker)
                return
            with attacker.store.lock:
                attacker.store.state.progression.local_pk_points += 1
                attacker.character.fame += 1
                attacker.store.save()
            attacker._grant_first_pvp_lunhuiyan_soul(self)
            attacker._add_player_kill_crime(self)
            attacker._record_pvp_contacts(self)
            attacker._send_stats({StatType.FAME: attacker.character.fame})
            attacker._send_system_chat(
                f"击败 {self.character.name}，本服决斗积分 +1。"
            )
            self._send_player_dead_box(attacker)

    def _can_attack_player(self, target: FakeFlashSession) -> bool:
        if (
            self.hub is not None
            and self.entered_game
            and target.entered_game
            and self.chunin_active
            and target.chunin_active
            and self.character.map_id in {504_000_000, 505_000_000}
            and target.character.map_id == self.character.map_id
            and self.copy_instance_id == target.copy_instance_id
            and (
                self.character.map_id == 505_000_000
                or self.chunin_opponent_id == target.character.character_id
            )
            and time.monotonic() >= self.chunin_protect_until
            and time.monotonic() >= target.chunin_protect_until
            and target in self.hub.visible_peers(self)
        ):
            return True
        if (
            self.hub is not None
            and self.entered_game
            and target.entered_game
            and self.war_battle_active
            and target.war_battle_active
            and self.war_battle_channel == target.war_battle_channel
            and self.war_battle_team in (0, 1)
            and target.war_battle_team in (0, 1)
            and self.war_battle_team != target.war_battle_team
            and self.character.map_id == 100_020_000
            and target.character.map_id == 100_020_000
            and time.monotonic() >= self.war_battle_protect_until
            and time.monotonic() >= target.war_battle_protect_until
            and target in self.hub.visible_peers(self)
        ):
            return True
        if (
            self.hub is not None
            and self.entered_game
            and target.entered_game
            and self.war_3v3_match_id > 0
            and self.war_3v3_match_id == target.war_3v3_match_id
            and self.war_3v3_team in (0, 1)
            and target.war_3v3_team in (0, 1)
            and self.war_3v3_team != target.war_3v3_team
            and self.character.map_id == 100_030_000
            and target.character.map_id == 100_030_000
            and self.war_3v3_match_id in self.hub.war_3v3_matches
            and time.monotonic() >= self.war_3v3_protect_until
            and time.monotonic() >= target.war_3v3_protect_until
            and target in self.hub.visible_peers(self)
        ):
            return True
        if (
            self.hub is not None
            and self.entered_game
            and target.entered_game
            and self.character.map_id == 401_000_002
            and target.character.map_id == 401_000_002
            and self.local_pk_opponent_id == target.character.character_id
            and target.local_pk_opponent_id == self.character.character_id
            and time.monotonic() >= self.local_pk_protect_until
            and time.monotonic() >= target.local_pk_protect_until
            and target in self.hub.visible_peers(self)
        ):
            return True
        if (
            self.hub is not None
            and self.entered_game
            and target.entered_game
            and self.muye_battle_team in (1, 2)
            and target.muye_battle_team in (1, 2)
            and self.muye_battle_team != target.muye_battle_team
            and target in self.hub.visible_peers(self)
        ):
            return True
        # ── 普通图的那一道 PK 闸：按原版 `PVPHandler.canAttackPlayer:346-405` 的口径重做。
        # 10-25 改前三条自造：① `target.pvp_mode == 1` 也拒 ⇒ "我开全体、对方开着普通就打不动"，
        # 而原版**只看我自己的模式**（`switch(this.pvpMode)`，压根不读目标的模式）；
        # ② 等级写死 `PVP_MIN_LEVEL=45`（原版是 `Pvp/open.pkLevel`，现在读同一份 json）；
        # ③ 同队**无条件**拒 ⇒ 原版只有"组队模式"才拒同队（全体模式打错队友本来就是原版的惩罚）。
        # 补上原版有、这里整条缺的两条：**等级差 ≤ player2playerLevel(15)** 与 **安全图禁止 PK**
        # （`peaceMaps` 第一张就是 100000000 木叶村 ⇒ 在村里打不了人是规则不是 bug）。
        # ⚠ 原版的"安全图"那一条还带 `&& !目标.isFlagFighting`（`Character.as:1658` 打架旗），
        #    打架旗要服务端推 buff 才有（`PVPHandler:520-553`）⇒ 这里先无条件按安全图拒，
        #    TODO(#352) 等打架旗进协议再放开。
        配置 = self._pvp配置()
        门槛 = int(配置.get("pkLevel", 45))
        范围 = int(配置.get("player2playerLevel", 99))
        我级 = int(self.character.level)
        他级 = int(target.character.level)
        if (
            self.hub is None
            or target is self
            or not self.entered_game
            or not target.entered_game
            or int(self.pvp_mode or 1) == 1
            or target not in self.hub.visible_peers(self)
        ):
            return False
        if int(self.pvp_mode or 1) == 2 and self._same_party_as(target):
            return False
        if int(self.pvp_mode or 1) == 3 and self._same_family_as(target):
            return False
        if 我级 < 门槛 or 他级 < 门槛:
            return False
        if abs(我级 - 他级) > 范围:
            return False
        if int(self.character.map_id) in {int(v) for v in 配置.get("peaceMaps", [])}:
            return False
        return True

    def _consume_skill_cast(
        self,
        skill_state: SkillState,
        definition: SkillDefinition,
        *,
        cost_multiplier: int = 1,
        allow_active_cooldown: bool = False,
    ) -> bool:
        """Validate and consume one cast's cooldown, MP, essence, and client cooldown state."""
        if self._is_mp_sealed():
            self._send_system_chat("五行封印期间无法释放忍术。")
            return False
        now_ms = int(time.time() * 1_000)
        skill_level = self._effective_skill_level(skill_state)
        cooldown_remaining_ms = (
            self.store.state.skill_cooldowns.get(definition.skill_id, 0) - now_ms
        )
        cooldown_remaining = cooldown_remaining_ms / 1_000
        if (
            not allow_active_cooldown
            and cooldown_remaining > self.COOLDOWN_GRACE_SECONDS
        ):
            self.send_text(
                f"{op(ServerOpcode.COOLDOWN)}:{definition.skill_id}:"
                f"{round(cooldown_remaining * 1_000)}"
            )
            return False
        cost_multiplier = max(1, int(cost_multiplier))
        forbidden_balance = FORBIDDEN_SKILL_BALANCE.get(definition.skill_id)
        project_balance = PROJECT_SPECIAL_SKILL_BALANCE.get(definition.skill_id)
        balance = forbidden_balance or project_balance
        if project_balance is not None:
            mp_cost = project_special_skill_mp_cost(
                definition.skill_id,
                skill_level,
                self._current_max_mp(),
            )
        elif balance is None:
            mp_cost = definition.mp_cost(skill_level)
        else:
            mp_cost = max(
                1,
                round(
                    self._current_max_mp()
                    * balance["max_mp_percent"]
                    / 100.0
                ),
            )
        mp_cost *= cost_multiplier
        zq_cost = definition.zq_cost(skill_level) * cost_multiplier
        if self.character.mp < mp_cost or self.character.zq < zq_cost:
            self._send_system_chat("查克拉或查克拉精华不足，无法释放这个技能。")
            return False
        cooldown_ms = definition.cooldown_ms(skill_level)
        if definition.skill_id == 4_012:
            cooldown_ms *= cost_multiplier
        mastery_changed = False
        with self.store.lock:
            self.character.mp -= mp_cost
            self.character.zq -= zq_cost
            mastery_changed = self._increase_skill_mastery(
                skill_state,
                definition,
            )
            if cooldown_ms:
                self.store.state.skill_cooldowns[definition.skill_id] = (
                    now_ms + cooldown_ms
                )
                # A browser refresh creates a new store/session immediately;
                # journal only the deadline before acknowledging the cast.
                self.store.request_cooldown_save()
        self._schedule_combat_save()
        resource_updates = {StatType.MP: self.character.mp}
        if zq_cost:
            resource_updates[StatType.ZQ] = self.character.zq
        self._send_stats(resource_updates)
        if mastery_changed:
            self._send_skill_update(skill_state)
        if cooldown_ms:
            self.send_text(
                f"{op(ServerOpcode.COOLDOWN)}:{definition.skill_id}:{cooldown_ms}"
            )
        return True

    def _consume_or_reuse_skill_cast(
        self,
        skill_state: SkillState,
        definition: SkillDefinition,
    ) -> bool:
        """Reuse a PVP-announced cast when its monster impact arrives afterward."""
        now = time.monotonic()
        casts = [
            expires_at
            for expires_at in self.preconsumed_skill_casts.get(
                definition.skill_id,
                (),
            )
            if expires_at > now
        ]
        if casts:
            casts.pop(0)
            if casts:
                self.preconsumed_skill_casts[definition.skill_id] = casts
            else:
                self.preconsumed_skill_casts.pop(definition.skill_id, None)
            return True
        return self._consume_skill_cast(skill_state, definition)

    def _cast_self_skill_buff(
        self,
        read_str: str,
        skill_state: SkillState,
        definition: SkillDefinition,
    ) -> bool:
        """Apply one original self or friendly-area Buff to validated recipients."""
        buff_type = COMBAT_BUFF_TYPE_BY_EFFECT.get(definition.effect_type)
        if buff_type is None or not self._consume_skill_cast(skill_state, definition):
            return False
        skill_level = self._effective_skill_level(skill_state)
        if self.random.random() * 100 >= definition.trigger_percent(skill_level):
            return True
        duration_ms = definition.effect_duration_ms(skill_level)
        if definition.effect_type == "light_sight" and duration_ms <= 0:
            duration_ms = max(1_000, definition.cooldown_ms(skill_level))
        if duration_ms <= 0:
            return True
        targets = self._support_skill_targets(read_str, definition)
        for target in targets:
            target._apply_timed_skill_buff(
                buff_type=buff_type,
                skill_id=definition.skill_id,
                skill_level=skill_level,
                value_percent=definition.effect_value(skill_level),
                duration_ms=duration_ms,
            )
        return True

    def _apply_timed_skill_buff(
        self,
        *,
        buff_type: CombatBuffType,
        skill_id: int,
        skill_level: int,
        value_percent: float,
        duration_ms: int,
        effect_type: str = "",
        source_character_id: int = 0,
        source_monster_id: int = 0,
        metadata: dict[str, int | float | str] | None = None,
    ) -> None:
        """Persist and display one player or pet Buff on this session."""
        duration_ms = max(1, int(duration_ms))
        now_ms = int(time.time() * 1_000)
        with self.store.lock:
            payload: dict[str, int | float | str] = {
                "skill_id": skill_id,
                "skill_level": skill_level,
                "value_percent": value_percent,
                "expires_at": now_ms + duration_ms,
                "effect_type": effect_type,
                "source_character_id": source_character_id,
                "source_monster_id": source_monster_id,
                "next_tick_at": now_ms + 1_000,
            }
            if metadata:
                payload.update(metadata)
            self.store.state.active_skill_buffs[op(buff_type)] = payload
            self.store.save()
        encoded_value = format(value_percent / 100.0, ".6g")
        self.send_text(
            f"{op(ServerOpcode.GIVE_BUFF)}:{op(buff_type)}&{encoded_value}&"
            f"{skill_id}&{skill_level}&{duration_ms}"
        )
        if (
            op(buff_type) == op(CombatBuffType.DARKSIGHT)
            or op(buff_type)
            in {op(value) for value in COMBAT_DEBUFF_TYPE_BY_EFFECT.values()}
        ):
            self._send_visible(
                f"{op(ServerOpcode.GIVE_FOREIGN_BUFF)}:"
                f"{self.character.character_id}:{op(buff_type)}&{encoded_value}&"
                f"{skill_id}&{skill_level}&{duration_ms}:0",
                include_self=False,
            )
        self._send_all_stats()

    def _apply_player_skill_status(
        self,
        definition: SkillDefinition,
        skill_level: int,
        *,
        source_character_id: int,
        source_monster_id: int = 0,
    ) -> bool:
        """Apply one authoritative Debuff to this player after resistance."""
        buff_type = COMBAT_DEBUFF_TYPE_BY_EFFECT.get(definition.effect_type)
        if buff_type is None or not self._skill_status_triggered(
            definition,
            skill_level,
            player_target=self,
        ):
            return False
        transfer_target = self._debuff_transfer_target(source_character_id)
        if transfer_target is not None:
            transfer_target._apply_timed_skill_buff(
                buff_type=buff_type,
                skill_id=definition.skill_id,
                skill_level=skill_level,
                value_percent=definition.effect_value(skill_level),
                duration_ms=max(1_000, definition.effect_duration_ms(skill_level)),
                effect_type=definition.effect_type,
                source_character_id=self.character.character_id,
            )
            return True
        self._apply_timed_skill_buff(
            buff_type=buff_type,
            skill_id=definition.skill_id,
            skill_level=skill_level,
            value_percent=definition.effect_value(skill_level),
            duration_ms=max(1_000, definition.effect_duration_ms(skill_level)),
            effect_type=definition.effect_type,
            source_character_id=source_character_id,
            source_monster_id=source_monster_id,
        )
        return True

    def _debuff_transfer_target(
        self,
        source_character_id: int,
    ) -> FakeFlashSession | None:
        """Return the online PvP source when 乾坤大挪移 transfers this Debuff."""
        passive_state = self.store.state.skills.get(3_335)
        passive = GAME_DATA_CATALOG.get_skill_definition(3_335)
        if passive_state is None or passive is None or self.hub is None:
            return None
        source = self.hub.session_for_character(source_character_id)
        if (
            source is None
            or source is self
            or not source.entered_game
            or source._is_dead()
            or source.line_id != self.line_id
            or source.character.map_id != self.character.map_id
            or source.copy_instance_id != self.copy_instance_id
        ):
            return None
        probability = max(0.0, min(100.0, passive.debuff_transfer_probability))
        if probability <= 0 or probability < self.random.randint(0, 100):
            return None
        return source

    def _cancel_dark_sight_for_attack(self) -> bool:
        """Break invisibility after an offensive action has passed validation."""
        return self._consume_active_skill_buff(CombatBuffType.DARKSIGHT)

    def _is_damage_invincible(self) -> bool:
        """Honor ordinary invincibility and Izanagi's first five seconds."""
        if self._has_active_skill_buff(CombatBuffType.INVINCIBLE):
            return True
        payload = self._izanagi_payload()
        return bool(
            payload is not None
            and self._safe_int(payload.get("invincible_until"), 0)
            > int(time.time() * 1_000)
        )

    def _consume_active_skill_buff(self, buff_type: CombatBuffType) -> bool:
        """Consume one active Buff immediately and synchronize its native removal."""
        encoded_type = op(buff_type)
        with self.store.lock:
            if self.store.state.active_skill_buffs.pop(encoded_type, None) is None:
                return False
            self.store.save()
        self.send_text(f"{op(ServerOpcode.CANCEL_BUFF)}:{encoded_type}")
        if encoded_type == op(CombatBuffType.DARKSIGHT) or encoded_type in {
            op(value) for value in COMBAT_DEBUFF_TYPE_BY_EFFECT.values()
        }:
            self._send_visible(
                f"{op(ServerOpcode.CANCEL_FOREIGN_BUFF)}:"
                f"{self.character.character_id}:{encoded_type}",
                include_self=False,
            )
        self._send_all_stats()
        return True

    def _cap_damage_with_death_protection(self, damage: int) -> int:
        """Consume 生死相许 once when incoming damage would otherwise be lethal."""
        bounded = min(max(0, int(damage)), self.character.hp)
        if bounded < self.character.hp or self.character.hp <= 0:
            return bounded
        if not self._consume_active_skill_buff(CombatBuffType.COUPLE_PROTECT):
            return bounded
        return max(0, self.character.hp - 1)

    def _support_skill_targets(
        self,
        read_str: str,
        definition: SkillDefinition,
    ) -> tuple[FakeFlashSession, ...]:
        """Resolve the friendly players selected by original target-type 2 skills."""
        if definition.target_type == 3 or self.hub is None:
            return (self,)
        requested = set(self._selected_player_ids(read_str))
        requested.add(self.character.character_id)
        maximum_distance = (
            definition.effect_range(
                self._effective_skill_level(
                    self.store.state.skills.get(definition.skill_id)
                )
            )
            + self.PLAYER_ATTACK_SYNC_TOLERANCE
        )
        targets: list[FakeFlashSession] = []
        for character_id in requested:
            target = (
                self
                if character_id == self.character.character_id
                else self.hub.session_for_character(character_id)
            )
            if (
                target is None
                or not target.entered_game
                or target.character.map_id != self.character.map_id
                or target.line_id != self.line_id
                or target.copy_instance_id != self.copy_instance_id
                or (target.x - self.x) ** 2 + (target.y - self.y) ** 2
                > maximum_distance**2
                or (
                    target is not self
                    and not self._same_party_as(target)
                    and self._can_attack_player(target)
                )
            ):
                continue
            targets.append(target)
        return tuple(dict.fromkeys(targets)) or (self,)

    def _cast_light_sight(
        self,
        read_str: str,
        definition: SkillDefinition,
        skill_level: int,
    ) -> int:
        """Implement 闪光 exactly as the native deDarkSight level comparison."""
        if self.hub is None:
            return 0
        maximum_distance = (
            definition.effect_range(skill_level) + self.PLAYER_ATTACK_SYNC_TOLERANCE
        )
        revealed = 0
        for character_id in dict.fromkeys(self._selected_player_ids(read_str)):
            target = self.hub.session_for_character(character_id)
            if (
                target is None
                or target is self
                or target.character.map_id != self.character.map_id
                or target.line_id != self.line_id
                or target.copy_instance_id != self.copy_instance_id
                or self._same_party_as(target)
                or not self._can_attack_player(target)
                or (target.x - self.x) ** 2 + (target.y - self.y) ** 2
                > maximum_distance**2
            ):
                continue
            payload = target.store.state.active_skill_buffs.get(
                op(CombatBuffType.DARKSIGHT)
            )
            if (
                payload is None
                or target._safe_int(payload.get("expires_at"), 0)
                <= int(time.time() * 1_000)
                or target._safe_int(payload.get("skill_level"), 1) > skill_level
            ):
                continue
            if target._cancel_dark_sight_for_attack():
                revealed += 1
        return revealed

    def _cast_non_damage_skill(
        self,
        read_str: str,
        definition: SkillDefinition,
        skill_level: int,
    ) -> None:
        """Settle healing and movement skills that never produce a monster hit packet."""
        if definition.effect_type == "light_sight":
            self._cast_light_sight(read_str, definition, skill_level)
            return
        if definition.effect_type == "move_to_couple":
            self._move_to_bond_partner(attack=False)
            return
        if definition.effect_type == "move_to_couple_attack":
            self._move_to_bond_partner(attack=True)
            return
        if definition.effect_type == "move":
            return
        if definition.effect_type != "cure_hp":
            return
        target_sessions = list(self._support_skill_targets(read_str, definition))
        rate = max(0.0, definition.effect_value(skill_level))
        for target in dict.fromkeys(target_sessions):
            maximum_hp = target._current_max_hp()
            gain = max(1, round(maximum_hp * rate / 100.0))
            with target.store.lock:
                previous = target.character.hp
                target.character.hp = min(maximum_hp, target.character.hp + gain)
                target.store.save()
            if target.character.hp == previous:
                continue
            target._send_stats({StatType.HP: target.character.hp})
            target._send_visible(
                f"{op(ServerOpcode.PLAYER_HP)}:{target.character.character_id}:"
                f"{maximum_hp}:{target.character.hp}"
            )

    def _legacy_revive_skill_targets(self, *, all_targets: bool) -> int:
        """Apply the resurrection semantics of Edo Tensei and Rinne Tensei."""
        candidates = [
            target
            for target in self._monster_world_sessions()
            if target is not self and target._is_dead()
        ]
        if self.hub is not None:
            party = self.hub.party_for(self.character.character_id)
            if party is not None:
                candidates = [
                    target
                    for target in candidates
                    if target.character.character_id in party.member_ids
                ]
        candidates.sort(
            key=lambda target: (target.x - self.x) ** 2 + (target.y - self.y) ** 2
        )
        if not all_targets:
            candidates = candidates[:1]
        for target in candidates:
            target._complete_revive(ReviveMode.IN_PLACE)
        if not candidates:
            self._send_character_notice("当前范围内没有可复活的目标。")
        return len(candidates)

    def _revive_skill_candidates(
        self,
        read_str: str,
        *,
        all_targets: bool,
    ) -> list[FakeFlashSession]:
        """Resolve dead, not-yet-reviving players for a resurrection skill."""
        candidates = [
            target
            for target in self._monster_world_sessions()
            if target is not self
            and target._is_dead()
            and not target.pending_in_place_revive_at
        ]
        party = (
            self.hub.party_for(self.character.character_id)
            if self.hub is not None
            else None
        )
        if party is not None:
            candidates = [
                target
                for target in candidates
                if target.character.character_id in party.member_ids
            ]
        requested = set(self._selected_player_ids(read_str))
        if not requested:
            return []
        explicitly_selected = [
            target
            for target in candidates
            if target.character.character_id in requested
        ]
        if not explicitly_selected:
            return []
        if not all_targets:
            candidates = explicitly_selected
        candidates.sort(
            key=lambda target: (target.x - self.x) ** 2 + (target.y - self.y) ** 2
        )
        if not all_targets:
            candidates = candidates[:1]
        return candidates

    def _schedule_skill_revive(
        self,
        *,
        controller: FakeFlashSession,
        controlled: bool,
    ) -> bool:
        """Start the native five-second in-place countdown for a skill revive."""
        if not self._is_dead() or self.pending_in_place_revive_at:
            return False
        now = time.monotonic()
        if not self.death_started_at:
            self.death_started_at = now
            self.death_map_id = self.character.map_id
            self.death_position = (self.x, self.y)
        self.auto_return_revive_at = 0.0
        self.pending_in_place_revive_at = now + self.IN_PLACE_REVIVE_SECONDS
        self.pending_skill_revive_kind = "edo_control" if controlled else "skill"
        self.pending_skill_revive_controller_id = controller.character.character_id
        self.send_text(
            f"{op(ServerOpcode.PLAYER_DEAD_BOX)}:2:{self.IN_PLACE_REVIVE_SECONDS}"
        )
        return True

    @staticmethod
    def _is_ai_combat_ninjutsu(skill_id: int) -> bool:
        """Allow career, world, and non-couple other ninjutsu only."""
        return skill_id in {
            1_001_001,
            1_001_002,
            1_001_003,
            2_001_001,
            2_001_002,
            2_001_003,
            3_001_001,
            3_001_002,
            3_001_003,
            4_001_001,
            4_001_002,
            4_001_003,
            1_002_001,
            1_002_002,
            1_002_003,
            2_000,
            2_001,
            2_002,
            2_003,
            2_004,
            3_110,
            3_120,
            3_130,
            3_140,
        }

    def _next_ai_combat_ninjutsu(
        self,
        cursor: int,
    ) -> tuple[SkillDefinition | None, int]:
        candidates: list[tuple[SkillDefinition, int]] = []
        for skill_id, state in sorted(self.store.state.skills.items()):
            if state.level <= 0 or not self._is_ai_combat_ninjutsu(skill_id):
                continue
            definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
            if definition is None:
                continue
            candidates.append((definition, self._effective_skill_level(state)))
        if not candidates:
            return None, 1
        return candidates[max(0, cursor) % len(candidates)]

    @staticmethod
    def _project_skill_prerequisite(skill_id: int) -> int:
        return {
            MULTI_SHADOW_CLONE_SKILL_ID: SHADOW_CLONE_SKILL_ID,
            FLYING_RAIJIN_MARK_SKILL_ID: FLYING_RAIJIN_INSTANT_SKILL_ID,
        }.get(skill_id, 0)

    def _has_project_skill_prerequisite(self, skill_id: int) -> bool:
        prerequisite = self._project_skill_prerequisite(skill_id)
        if prerequisite <= 0 or prerequisite in self.store.state.skills:
            return True
        self._send_character_notice("请先学习前置特别忍术。")
        return False

    def _broadcast_shadow_clone_despawn(self, clone: ShadowCloneState) -> None:
        """Publish spatial audio while clients can still resolve the clone actor."""
        self._broadcast_player_attack_info(
            character_id=clone.actor_id,
            skill_id=clone.skill_id,
            skill_level=1,
            x=clone.x,
            y=clone.y,
            stance=0,
            direction=0 if clone.facing_right else 1,
            speed=0,
            attack=0,
            defence=0,
            critical=0,
            evasion=0,
            tag={"semantic": "shadow_clone_despawn"},
        )

    def _apply_player_damage_to_shadow_clone(
        self,
        owner: FakeFlashSession,
        clone: ShadowCloneState,
        definition: SkillDefinition | None,
        skill_level: int,
    ) -> int:
        """Settle an authorized hostile player hit against a transient clone."""
        if clone.hp <= 0 or clone.actor_id not in owner.shadow_clones:
            return 0
        ignored_defence = min(100, max(0, self._current_ignore_defence()))
        effective_defence = round(
            clone.defence * (100 - ignored_defence) / 100.0
        )
        raw_damage = round(
            self._current_attack()
            * self.MONSTER_DAMAGE_REDUCTION_BASE
            / (self.MONSTER_DAMAGE_REDUCTION_BASE + max(0, effective_defence))
        )
        if definition is not None:
            raw_damage = round(
                raw_damage * definition.damage_percent(skill_level) / 100.0
            )
        critical = self._roll_combat_rate(self._current_critical())
        if critical:
            raw_damage *= self.CRITICAL_DAMAGE_MULTIPLIER
        damage = min(clone.hp, max(1, raw_damage))
        clone.hp -= damage
        self._mark_combat()
        owner._mark_combat()
        direction = 1 if clone.x >= self.x else -1
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_DAMAGE_PLAYER)}:"
            f"{self.character.character_id}:{damage}:{int(critical)}:"
            f"{definition.skill_id if definition is not None else 0}:"
            f"{skill_level}:false:{direction}:{clone.actor_id}"
        )
        self._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{clone.actor_id}:"
            f"{clone.max_hp}:{clone.hp}"
        )
        if clone.hp <= 0:
            owner._remove_shadow_clone(clone.actor_id)
        return damage

    def _shadow_clone_can_attack(
        self,
        clone: ShadowCloneState,
        target_x: int,
        target_y: int,
        target_foothold: int = 0,
    ) -> bool:
        if abs(target_x - clone.x) > 210:
            return False
        if self.current_map is None:
            return abs(target_y - clone.y) <= 120
        clone_floor = self._shadow_clone_floor(clone.x, clone.y, clone.foothold)
        target_floor = self._shadow_clone_floor(target_x, target_y, target_foothold)
        return (
            clone_floor is not None
            and target_floor is not None
            and clone_floor.foothold_id == target_floor.foothold_id
        )

    def _apply_shadow_clone_player_damage(
        self,
        clone: ShadowCloneState,
        target: FakeFlashSession,
        skill_definition: SkillDefinition | None = None,
        skill_level: int = 1,
    ) -> None:
        if target._is_dead() or not self._can_attack_player(target):
            return
        raw_damage = round(
            clone.attack
            * self.MONSTER_DAMAGE_REDUCTION_BASE
            / (
                self.MONSTER_DAMAGE_REDUCTION_BASE
                + max(0, target._current_defence())
            )
        )
        if skill_definition is not None:
            raw_damage = round(
                raw_damage
                * skill_definition.damage_percent(skill_level)
                / 100.0
            )
        critical = self.random.randrange(self.COMBAT_RATE_SCALE) < min(
            self.COMBAT_RATE_CAP,
            max(0, clone.critical),
        )
        if critical:
            raw_damage *= self.CRITICAL_DAMAGE_MULTIPLIER
        raw_damage = round(
            raw_damage * (100 - min(100, max(0, target._current_damage_reduce()))) / 100
        )
        yata_reduction = target._yata_mirror_resistance_percent(skill_definition)
        raw_damage = round(raw_damage * (100 - yata_reduction) / 100.0)
        damage = (
            0
            if target._is_damage_invincible()
            else target._cap_damage_with_death_protection(
                min(max(1, raw_damage), target.character.hp)
            )
        )
        with target.store.lock:
            target.character.hp -= damage
        target._schedule_combat_save()
        target._mark_combat()
        self._mark_combat()
        target._send_visible(
            f"{op(ServerOpcode.PLAYER_DAMAGE_PLAYER)}:{clone.actor_id}:{damage}:"
            f"{int(critical)}:0:1:false:{1 if target.x >= clone.x else -1}:"
            f"{target.character.character_id}"
        )
        target._send_visible(
            f"{op(ServerOpcode.PLAYER_HP)}:{target.character.character_id}:"
            f"{target._current_max_hp()}:{target.character.hp}"
        )
        target._send_stats({StatType.HP: target.character.hp})
        if skill_definition is not None:
            target._apply_player_skill_status(
                skill_definition,
                skill_level,
                source_character_id=self.character.character_id,
            )
        if target._is_dead() and not target._try_izanagi_revive():
            target._release_global_battle_items("death")
            target._send_player_dead_box(self)

    def _send_flying_raijin_buff_state(
        self,
        skill_id: int,
        *,
        active: bool,
        duration_ms: int = 0,
    ) -> None:
        """Update the caster-only visual timer without applying combat stats."""
        self._send_player_attack_info(
            character_id=self.character.character_id,
            skill_id=skill_id,
            skill_level=1,
            x=self.x,
            y=self.y,
            stance=0,
            direction=self.direction,
            speed=0,
            attack=0,
            defence=0,
            critical=0,
            evasion=0,
            tag={
                "semantic": "flying_raijin_state",
                "active": bool(active),
                "duration_ms": max(0, int(duration_ms)),
            },
        )

    def _send_shadow_clone_buff_state(
        self,
        skill_id: int,
        *,
        active: bool,
        duration_ms: int = 0,
    ) -> None:
        """Show the authoritative clone lifetime in the caster's Buff panel."""
        self._send_player_attack_info(
            character_id=self.character.character_id,
            skill_id=skill_id,
            skill_level=1,
            x=self.x,
            y=self.y,
            stance=0,
            direction=self.direction,
            speed=0,
            attack=0,
            defence=0,
            critical=0,
            evasion=0,
            tag={
                "semantic": "shadow_clone_state",
                "active": bool(active),
                "duration_ms": max(0, int(duration_ms)),
            },
        )

    def _broadcast_flying_raijin_phase(
        self,
        skill_id: int,
        phase: str,
        x: int,
        y: int,
    ) -> None:
        """Render one explicit departure, placement, or arrival at its true point."""
        self._broadcast_player_attack_info(
            character_id=self.character.character_id,
            skill_id=skill_id,
            skill_level=1,
            x=x,
            y=y,
            stance=0,
            direction=self.direction,
            speed=0,
            attack=0,
            defence=0,
            critical=0,
            evasion=0,
            tag={"semantic": "flying_raijin_phase", "phase": phase},
        )

    def _cast_project_special_skill(
        self,
        read_str: str,
        skill_state: SkillState,
        definition: SkillDefinition,
    ) -> bool:
        skill_id = definition.skill_id
        if not self._has_project_skill_prerequisite(skill_id):
            return False
        if skill_id in SHADOW_CLONE_SKILL_IDS:
            if not self._consume_or_reuse_skill_cast(skill_state, definition):
                return False
            self._mark_combat()
            return self._spawn_shadow_clones(skill_id)
        if skill_id == FLYING_RAIJIN_INSTANT_SKILL_ID:
            target = self._selected_flying_raijin_target(read_str)
            if target is None:
                self._send_character_notice(
                    "请选择同图怪物、敌对玩家或队友作为飞雷神目标。"
                )
                self.send_text(f"{op(ServerOpcode.COOLDOWN)}:{skill_id}:0")
                return False
            now = time.monotonic()
            chain_open = (
                self.flying_raijin_instant_chain_until > now
            )
            if not self._consume_skill_cast(
                skill_state,
                definition,
                allow_active_cooldown=chain_open,
            ):
                return False
            origin_x, origin_y = self.x, self.y
            target_x, target_y, target_foothold, target_facing_right = target
            behind_x = target_x - 60 if target_facing_right else target_x + 60
            self._broadcast_flying_raijin_phase(
                skill_id,
                "departure",
                origin_x,
                origin_y,
            )
            self._commit_flying_raijin_position(
                behind_x,
                target_y,
                target_foothold,
            )
            self._broadcast_flying_raijin_phase(
                skill_id,
                "arrival",
                self.x,
                self.y,
            )
            if not chain_open:
                # Keep the authoritative deadline persisted during the five-second
                # second-cast window. The client is unlocked explicitly below;
                # a refresh therefore cannot erase the cast.
                self.flying_raijin_instant_chain_until = (
                    now + FLYING_RAIJIN_INSTANT_CHAIN_WINDOW_SECONDS
                )
                self._send_flying_raijin_buff_state(
                    skill_id,
                    active=True,
                    duration_ms=round(
                        FLYING_RAIJIN_INSTANT_CHAIN_WINDOW_SECONDS * 1_000
                    ),
                )
                self.send_text(
                    f"{op(ServerOpcode.COOLDOWN)}:{FLYING_RAIJIN_INSTANT_SKILL_ID}:0"
                )
            else:
                self.flying_raijin_instant_chain_until = 0.0
                self._send_flying_raijin_buff_state(skill_id, active=False)
            return True
        if skill_id == FLYING_RAIJIN_MARK_SKILL_ID:
            now = time.monotonic()
            mark = self.flying_raijin_mark
            if mark is None or now >= mark.expires_at:
                cooldown_remaining = (
                    self.store.state.skill_cooldowns.get(skill_id, 0)
                    - int(time.time() * 1_000)
                )
                if cooldown_remaining > round(self.COOLDOWN_GRACE_SECONDS * 1_000):
                    self.send_text(
                        f"{op(ServerOpcode.COOLDOWN)}:{skill_id}:"
                        f"{cooldown_remaining}"
                    )
                    return False
                duration = PROJECT_SPECIAL_SKILL_BALANCE[skill_id]["duration_ms"] / 1_000
                self.flying_raijin_mark = FlyingRaijinMarkState(
                    map_id=self.character.map_id,
                    line_id=self.line_id,
                    copy_instance_id=self.copy_instance_id,
                    x=self.x,
                    y=self.y,
                    foothold=self.character.foothold,
                    expires_at=now + duration,
                )
                self._broadcast_flying_raijin_phase(
                    skill_id,
                    "mark_place",
                    self.x,
                    self.y,
                )
                self._send_flying_raijin_buff_state(
                    skill_id,
                    active=True,
                    duration_ms=round(duration * 1_000),
                )
                self.send_text(f"{op(ServerOpcode.COOLDOWN)}:{skill_id}:0")
                self._send_character_notice("已留下飞雷神标记，60秒内再次释放可返回。")
                return True
            if (
                mark.map_id != self.character.map_id
                or mark.line_id != self.line_id
                or mark.copy_instance_id != self.copy_instance_id
            ):
                self.flying_raijin_mark = None
                self._send_flying_raijin_buff_state(skill_id, active=False)
                self._send_character_notice("飞雷神标记已失效。")
                return False
            if not self._consume_skill_cast(skill_state, definition):
                return False
            origin_x, origin_y = self.x, self.y
            self.flying_raijin_mark = None
            self._broadcast_flying_raijin_phase(
                skill_id,
                "departure",
                origin_x,
                origin_y,
            )
            self._send_flying_raijin_buff_state(skill_id, active=False)
            self._commit_flying_raijin_position(
                mark.x,
                mark.y,
                mark.foothold,
                project_to_ground=False,
            )
            self._broadcast_flying_raijin_phase(
                skill_id,
                "arrival",
                self.x,
                self.y,
            )
            return True
        return False

    def _apply_direct_skill_damage(
        self,
        targets: Iterable[MonsterState],
        definition: SkillDefinition,
        skill_level: int,
    ) -> None:
        """Settle placeholder禁术 entries that have no client-generated impact phase."""
        for monster in targets:
            if monster.hp <= 0:
                continue
            monster.target_character_id = self.character.character_id
            monster.returning_home = False
            calculated, critical = self._calculate_player_damage(
                monster,
                definition.damage_percent(skill_level),
                force_hit=True,
            )
            damage = self._monster_damage_amount(monster, calculated)
            damage = self._apply_copy_damage_rules(monster, damage)
            self._record_world_boss_damage(monster, damage)
            self._record_xiulian_damage(monster, damage)
            monster.hp -= damage
            if self.arena_monster is monster and self.arena_opponent is not None:
                self.arena_opponent.hp = monster.hp
            if definition.skill_id == 4_008:
                self._apply_shiki_fujin_recoil(damage)
            self._send_visible(
                f"{op(ServerOpcode.DAMAGE_MONSTER)}:{monster.object_id}:{damage}"
            )
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:"
                f"{self._monster_hp_percent(monster)}"
            )
            if monster.hp == 0:
                self._handle_monster_killed(monster, critical=critical)

    def _cast_chibaku_tensei(
        self,
        read_str: str,
        definition: SkillDefinition,
        skill_level: int,
    ) -> bool:
        """Start the server-authoritative Chibaku damage/control timeline."""
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
        center_x = self._safe_int(fields[10], self.x) if len(fields) > 10 else self.x
        center_y = self._safe_int(fields[11], self.y) if len(fields) > 11 else self.y
        radius = definition.effect_range(skill_level)
        target_ids = tuple(
            monster.object_id
            for monster in self.monsters.values()
            if monster.hp > 0
            and (self._monster_render_position(monster)[0] - center_x) ** 2
            + (self._monster_render_position(monster)[1] - center_y) ** 2
            <= radius**2
        )
        # Do not emit any native 4010 visual packet here.  Flash/Ruffle routes
        # the cast and movement packets through BeatBackEffect, which can
        # freeze the entire client.  The shared timeline below still applies
        # the authoritative three damage phases.
        state = self.world_state or WorldMapState(self.monsters, self.drops)
        self.world_state = state
        state.pending_skill_effects.append(
            PendingWorldSkillEffect(
                skill_id=definition.skill_id,
                caster_id=self.character.character_id,
                skill_level=skill_level,
                center_x=center_x,
                center_y=center_y,
                target_ids=target_ids,
                phase=0,
                due_at=time.monotonic() + 0.35,
            )
        )
        return bool(target_ids)

    def _cast_advanced_skill(
        self,
        read_str: str,
        definition: SkillDefinition,
        skill_level: int,
        revive_targets: list[FakeFlashSession] | None = None,
    ) -> bool:
        """Execute禁术 rows whose original GameData has no normal hit workflow."""
        if definition.skill_id == 4_006:
            now_ms = int(time.time() * 1_000)
            self._apply_timed_skill_buff(
                buff_type=CombatBuffType.RECOVERY,
                skill_id=definition.skill_id,
                skill_level=skill_level,
                value_percent=0,
                duration_ms=IZANAGI_DURATION_MS,
                effect_type="izanagi",
                metadata={
                    "invincible_until": now_ms + IZANAGI_INVINCIBLE_MS,
                    "restore_hp": max(1, self.character.hp // 2),
                    "restore_mp": max(1, self.character.mp // 2),
                },
            )
            return False
        if definition.skill_id == 4_007:
            if revive_targets:
                self._send_edo_control_prompt(revive_targets[0])
            return False
        if definition.skill_id == 4_010:
            return self._cast_chibaku_tensei(read_str, definition, skill_level)
        if definition.skill_id == 4_012:
            for target in revive_targets or ():
                target._schedule_skill_revive(controller=self, controlled=False)
            return False
        targets = self._resolve_attack_targets(read_str, definition)
        if definition.multi_target and not targets:
            radius = definition.effect_range(skill_level)
            targets = [
                monster
                for monster in self.monsters.values()
                if monster.hp > 0
                and (self._monster_render_position(monster)[0] - self.x) ** 2
                + (self._monster_render_position(monster)[1] - self.y) ** 2
                <= radius**2
            ]
        self._apply_direct_skill_damage(
            targets if definition.multi_target else targets[:1],
            definition,
            skill_level,
        )
        return bool(targets)

    def _apply_attack(self, read_str: str) -> None:
        """Validate cooldown/resources, then apply hit, defence, and critical calculations."""
        if self._is_dead():
            return
        skill_state, skill_definition = self._resolve_attack_skill(read_str)
        if skill_definition is False:
            return
        if (
            isinstance(skill_definition, SkillDefinition)
            and self._reject_skill_for_current_location(
                skill_definition.skill_id,
                acknowledge=False,
            )
        ):
            return
        if (
            isinstance(skill_definition, SkillDefinition)
            and skill_state is not None
            and skill_definition.skill_id in PROJECT_SPECIAL_SKILL_BALANCE
        ):
            self._cast_project_special_skill(
                read_str,
                skill_state,
                skill_definition,
            )
            return
        if (
            isinstance(skill_definition, SkillDefinition)
            and skill_state is not None
            and skill_definition.target_type in {2, 3}
            and skill_definition.effect_type in COMBAT_BUFF_TYPE_BY_EFFECT
        ):
            if self._cast_self_skill_buff(read_str, skill_state, skill_definition):
                self._mark_combat()
            return
        if (
            isinstance(skill_definition, SkillDefinition)
            and skill_state is not None
            and (
                skill_definition.effect_type in NON_DAMAGE_SKILL_EFFECTS
                or skill_definition.skill_id in DIRECT_CAST_SKILL_IDS
            )
        ):
            revive_targets: list[FakeFlashSession] | None = None
            cost_multiplier = 1
            if skill_definition.skill_id in {4_007, 4_012}:
                if skill_definition.skill_id == 4_007 and self.pending_edo_prompt is not None:
                    self._send_character_notice("已有一个秽土转生选择正在等待确认。")
                    return
                revive_targets = self._revive_skill_candidates(
                    read_str,
                    all_targets=skill_definition.skill_id == 4_012,
                )
                if not revive_targets:
                    self._send_character_notice("当前场景没有尚未复活的合法目标。")
                    self.send_text(
                        f"{op(ServerOpcode.COOLDOWN)}:"
                        f"{skill_definition.skill_id}:0"
                    )
                    self._send_stats(
                        {
                            StatType.MP: self.character.mp,
                            StatType.ZQ: self.character.zq,
                        }
                    )
                    return
                if skill_definition.skill_id == 4_012:
                    cost_multiplier = len(revive_targets)
            consumed = (
                self._consume_skill_cast(
                    skill_state,
                    skill_definition,
                    cost_multiplier=cost_multiplier,
                )
                if skill_definition.skill_id in {4_007, 4_012}
                else self._consume_or_reuse_skill_cast(
                    skill_state,
                    skill_definition,
                )
            )
            if not consumed:
                return
            self._mark_combat()
            skill_level = self._effective_skill_level(skill_state)
            if skill_definition.skill_id in DIRECT_CAST_SKILL_IDS:
                if self._cast_advanced_skill(
                    read_str,
                    skill_definition,
                    skill_level,
                    revive_targets,
                ):
                    self._cancel_dark_sight_for_attack()
            else:
                self._cast_non_damage_skill(read_str, skill_definition, skill_level)
            return
        targets = self._resolve_attack_targets(
            read_str,
            skill_definition if isinstance(skill_definition, SkillDefinition) else None,
        )
        if not targets:
            return
        self.last_combat_target_monster_id = targets[0].object_id
        self._mark_combat()
        if isinstance(skill_definition, SkillDefinition):
            if skill_state is None or not self._consume_or_reuse_skill_cast(
                skill_state,
                skill_definition,
            ):
                return
            skill_level = self._effective_skill_level(skill_state)
            damage_percent = skill_definition.damage_percent(skill_level)
            target_limit = len(targets) if skill_definition.multi_target else 1
        else:
            damage_percent = 100
            target_limit = 1

        self._cancel_dark_sight_for_attack()
        resolved_targets = targets[:target_limit]
        hit_results: list[PlayerHitResult] = []
        client_claims = self._client_attack_claims(read_str)
        client_has_claims = bool(client_claims)
        client_claim_mode = self._attack_impact_opcode(read_str) is not None
        triggered_knockback = self._triggered_knockback_passive(
            skill_definition if isinstance(skill_definition, SkillDefinition) else None
        )
        triggered_knockback_any = False
        for monster in resolved_targets:
            monster.target_character_id = self.character.character_id
            monster.returning_home = False
            client_claim = client_claims.get(monster.object_id)
            if client_claim_mode and client_claim is not None:
                result = self._settle_client_pve_claim(
                    monster,
                    client_claim,
                )
                damage = result.damage
                critical = result.critical
            else:
                calculated_damage, critical = self._calculate_player_damage(
                    monster,
                    damage_percent,
                    force_hit=(
                        isinstance(skill_definition, SkillDefinition)
                        and skill_definition.skill_id == 4_009
                    ),
                )
                damage = self._monster_damage_amount(monster, calculated_damage)
                damage = self._apply_copy_damage_rules(monster, damage)
                monster.hp -= damage
            self._record_world_boss_damage(monster, damage)
            self._record_xiulian_damage(monster, damage)
            if self.arena_monster is monster and self.arena_opponent is not None:
                self.arena_opponent.hp = monster.hp
            hit_results.append(PlayerHitResult(monster, damage, critical))
            if damage > 0 and triggered_knockback is not None and monster.hp > 0:
                passive_definition, passive_level = triggered_knockback
                if self._skill_status_triggered(
                    passive_definition,
                    passive_level,
                    monster_target=monster,
                ):
                    triggered_knockback_any = self._begin_monster_knockback(
                        monster,
                        source_x=self.x,
                        skill_level=passive_level,
                        normal_knockback=True,
                    ) or triggered_knockback_any
            if (
                isinstance(skill_definition, SkillDefinition)
                and skill_definition.effect_type in COMBAT_DEBUFF_TYPE_BY_EFFECT
            ):
                self._apply_monster_skill_status(
                    monster,
                    skill_definition,
                    skill_level,
                )

        if self._attack_impact_opcode(read_str) is not None:
            self._send_mob_attack_result(
                read_str,
                hit_results,
                include_self=not client_has_claims,
                skill_trigger=(
                    triggered_knockback_any
                    if triggered_knockback is not None
                    else None
                ),
            )
        else:
            for result in hit_results:
                self._send_visible(
                    f"{op(ServerOpcode.DAMAGE_MONSTER)}:"
                    f"{result.monster.object_id}:{result.damage}"
                )
        if (
            isinstance(skill_definition, SkillDefinition)
            and skill_definition.skill_id in {4_009, THUNDER_FIREBALL_SKILL_ID}
            and hit_results
        ):
            thunder_fireball = (
                skill_definition.skill_id == THUNDER_FIREBALL_SKILL_ID
            )
            knockback_distance = (
                200 + 10 * max(1, skill_level)
                if thunder_fireball
                else None
            )
            knockback_targets = tuple(
                result.monster.object_id
                for result in hit_results
                if self._begin_monster_knockback(
                    result.monster,
                    source_x=self.x,
                    skill_level=skill_level,
                    distance_pixels=knockback_distance,
                )
            )
        else:
            knockback_targets = ()
        if knockback_targets:
            self._broadcast_player_attack_info(
                character_id=self.character.character_id,
                skill_id=skill_definition.skill_id,
                skill_level=skill_level,
                x=self.x,
                y=self.y,
                monsters=knockback_targets,
                stance=127,
                direction=(
                    0
                    if all(
                        self.monsters[target_id].x >= self.x
                        for target_id in knockback_targets
                    )
                    else 1
                ),
                tag={
                    "semantic": (
                        "knock_back" if thunder_fireball else "knock_up"
                    ),
                    "visual_all": 1,
                    "exact_center": 0 if thunder_fireball else 1,
                    "distance": knockback_distance or 0,
                    "duration_ms": 450 if thunder_fireball else 0,
                },
            )

        for result in hit_results:
            monster = result.monster
            hp_percent = self._monster_hp_percent(monster)
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:{hp_percent}"
            )
            if monster.hp == 0:
                self._handle_monster_killed(monster, critical=result.critical)
        if (
            isinstance(skill_definition, SkillDefinition)
            and skill_definition.effect_type == "suck_hp"
        ):
            recovered = round(
                sum(
                    result.damage
                    for result in hit_results
                    if self._skill_status_triggered(
                        skill_definition,
                        skill_level,
                        monster_target=result.monster,
                    )
                )
                * max(0.0, skill_definition.effect_value(skill_level))
                / 100.0
            )
            if recovered > 0:
                with self.store.lock:
                    self.character.hp = min(
                        self._current_max_hp(),
                        self.character.hp + recovered,
                    )
                    self.store.save()
                self._send_stats({StatType.HP: self.character.hp})
        self._apply_an_qi_damage(read_str)

    def _apply_an_qi_damage(self, read_str: str) -> None:
        """Apply client-triggered shuriken targets and emit AnQiDamageInfo action 2."""
        if not read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:"):
            return
        fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
        # PlayerAttackInfo.encode writes players, mobs, players_anqi, mobs_anqi,
        # then tag.  A non-null tag is metadata, never a shuriken target list.
        # Treating field 16 as targets suppressed the AN_QI action-2 response,
        # so the stock client never created its projectile/hit effect or sound.
        anqi_targets_index = 15
        if len(fields) <= anqi_targets_index or fields[anqi_targets_index] == "-":
            return
        if not self.store.state.progression.stage_progress.get("手里剑:开启", 1):
            return
        stage = self._cultivation_stage("手里剑", 7)
        level = self._an_qi_level()
        stage_config = GAME_DATA_CATALOG.get_cultivation_stage("AnQi", stage)
        levels = stage_config.get("levels") if isinstance(stage_config.get("levels"), dict) else {}
        level_data = levels.get(str(level), {}) if isinstance(levels, dict) else {}
        attack = stage_config.get("attack") if isinstance(stage_config.get("attack"), dict) else {}
        damage_rate = max(1, self._safe_int(level_data.get("atk_rate"), 1))
        target_limit = max(1, self._safe_int(attack.get("target"), 1))
        hits: list[tuple[MonsterState, int]] = []
        successful_hits = 0
        seen: set[int] = set()
        for raw_target_id in fields[anqi_targets_index].split("@"):
            object_id = self._safe_int(raw_target_id, -1)
            monster = self.monsters.get(object_id)
            if monster is None or monster.hp <= 0 or object_id in seen:
                continue
            seen.add(object_id)
            definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
            monster_evasion = self._monster_stat(
                monster,
                definition.evasion,
                EliteAttribute.EVASION,
            )
            monster_evasion = round(
                monster_evasion
                * max(0.0, 100.0 - self._monster_status_value(monster, "reduce_avd"))
                / 100.0
            )
            hit_chance = self._player_hit_chance(
                definition,
                monster_evasion,
                max(0, self.character.ap_dex),
            )
            if self.random.randrange(100) >= hit_chance:
                hits.append((monster, 0))
                if len(hits) >= target_limit:
                    break
                continue
            damage = self._monster_damage_amount(
                monster,
                max(1, round(self._current_attack() * damage_rate / 100)),
            )
            damage = self._apply_copy_damage_rules(monster, damage)
            self._record_world_boss_damage(monster, damage)
            self._record_xiulian_damage(monster, damage, "an_qi")
            monster.hp -= damage
            hits.append((monster, damage))
            successful_hits += 1
            if len(hits) >= target_limit:
                break
        if not hits:
            return
        encoded_hits = "@".join(f"{monster.object_id}&{damage}" for monster, damage in hits)
        self._send_visible(
            f"{op(ServerOpcode.AN_QI)}:{op(CultivationResponseAction.RESULT)}:"
            f"{self.character.character_id}:{stage}:{level}:{fields[5]}:{fields[6]}:{fields[7]}:"
            f"-:{encoded_hits}"
        )
        for monster, damage in hits:
            hp_percent = self._monster_hp_percent(monster)
            self._send_visible(
                f"{op(ServerOpcode.SHOW_MONSTER_HP)}:{monster.object_id}:{hp_percent}"
            )
            if damage > 0 and monster.hp == 0:
                self._handle_monster_killed(monster)
        mastery, mastery_max = self._an_qi_mastery(stage, level)
        if successful_hits > 0 and mastery < mastery_max:
            mastery = min(mastery_max, mastery + successful_hits)
            with self.store.lock:
                if mastery >= mastery_max and level < 4:
                    self.store.state.progression.stages["手里剑:等级"] = level + 1
                    self.store.state.progression.stage_progress["手里剑"] = 0
                else:
                    self.store.state.progression.stage_progress["手里剑"] = mastery
                self.store.save()
            self._send_an_qi_state()

    def _calculate_player_damage(
        self,
        monster: MonsterState,
        damage_percent: int,
        *,
        force_hit: bool = False,
    ) -> tuple[int, bool]:
        """Calculate one hit and preserve its critical flag for Flash presentation."""
        if self.arena_monster is monster and self.arena_opponent is not None:
            mitigation = max(0, self.arena_opponent.defence - self.character.ap_dex // 2)
            damage = max(
                1,
                round(
                    max(1, self._current_attack() - mitigation)
                    * damage_percent
                    / 100
                ),
            )
            critical = self._roll_combat_rate(self._current_critical())
            if critical:
                damage *= self.CRITICAL_DAMAGE_MULTIPLIER
            return damage, critical
        definition = GAME_DATA_CATALOG.get_monster_definition(monster.template_id)
        dexterity = max(0, self.character.ap_dex)
        monster_evasion = self._monster_stat(
            monster, definition.evasion, EliteAttribute.EVASION
        )
        monster_evasion = round(
            monster_evasion
            * max(0.0, 100.0 - self._monster_status_value(monster, "reduce_avd"))
            / 100.0
        )
        hit_chance = self._player_hit_chance(definition, monster_evasion, dexterity)
        if not force_hit and self.random.randrange(100) >= hit_chance:
            return 0, False
        # _current_attack already applies equipment, item, and skill percentages
        # independently to the same flat subtotal. Do not multiply that result again.
        attack = self._current_attack()
        ignored_defence = min(
            100,
            max(
                0,
                self._current_ignore_defence(),
                self._monster_status_value(monster, "pet_ignore_def"),
            ),
        )
        monster_defence = self._monster_stat(
            monster, definition.defence, EliteAttribute.DEFENCE
        )
        defence_reduction = max(
            self._monster_status_value(monster, "lose_eq_def"),
            self._monster_status_value(monster, "reduce_def"),
        )
        monster_defence = round(
            monster_defence * max(0.0, 100.0 - defence_reduction) / 100.0
        )
        effective_defence = round(monster_defence * (100 - ignored_defence) / 100)
        mitigation = max(0, effective_defence - dexterity // 2)
        damage = max(1, round(max(1, attack - mitigation) * damage_percent / 100))
        critical = self._roll_combat_rate(self._current_critical())
        damage = EDITOR_RUNTIME.formula("combat", damage, critical=critical)
        extra_attack_rate = min(
            100,
            max(0, self._passive_skill_effect_value("attack_twice_on_attack")),
        )
        if extra_attack_rate and self.random.random() * 100 < extra_attack_rate:
            damage *= 2
        return damage, critical

    def _player_hit_chance(
        self,
        definition: MonsterDefinition,
        monster_evasion: int,
        dexterity: int | None = None,
    ) -> int:
        """Scale authored evasion against level and dexterity without a 35% floor trap."""
        effective_dexterity = max(
            0,
            self.character.ap_dex if dexterity is None else dexterity,
        )
        precision = max(
            100,
            self.character.level * 100 + effective_dexterity * 10,
        )
        evasion = max(0, monster_evasion)
        evasion_penalty = round(evasion * 35 / max(1, evasion + precision))
        level_penalty = max(0, definition.level - self.character.level) * 2
        dexterity_bonus = min(
            10,
            effective_dexterity // max(1, self.character.level * 20),
        )
        return max(
            55,
            min(98, 95 - evasion_penalty - level_penalty + dexterity_bonus),
        )

    def _roll_combat_rate(self, value: int) -> bool:
        """Roll original per-mille combat stats, capped at the game's 50 percent limit."""
        chance = min(self.COMBAT_RATE_CAP, max(0, value))
        return self.random.randrange(self.COMBAT_RATE_SCALE) < chance

    def _attack_skill_id(self, read_str: str) -> int:
        """Read the skill ID from either the animation or impact phase."""
        if read_str.startswith(f"{op(ClientOpcode.PLAYER_ATTACK)}:"):
            fields = self._request_fields(read_str, ClientOpcode.PLAYER_ATTACK)
            return self._safe_int(fields[8], 0) if len(fields) > 8 else 0
        attack_opcodes = (
            ClientOpcode.MOB_ATTACK,
            ClientOpcode.CLOSE_RANGE_ATTACK,
            ClientOpcode.RANGED_ATTACK,
            ClientOpcode.MAGIC_ATTACK,
        )
        attack_opcode = next(
            (
                opcode
                for opcode in attack_opcodes
                if read_str.startswith(f"{op(opcode)}:")
            ),
            None,
        )
        if attack_opcode is not None:
            fields = self._request_fields(read_str, attack_opcode)
            if len(fields) > 9:
                return self._safe_int(fields[9], 0)
            return self._safe_int(fields[6], 0) if len(fields) > 6 else 0
        return 0

    def _attack_impact_opcode(self, read_str: str) -> ClientOpcode | None:
        """Return the AttackInfo opcode when this packet carries a PvE impact claim."""
        for attack_opcode in (
            ClientOpcode.MOB_ATTACK,
            ClientOpcode.CLOSE_RANGE_ATTACK,
            ClientOpcode.RANGED_ATTACK,
            ClientOpcode.MAGIC_ATTACK,
        ):
            if read_str.startswith(f"{op(attack_opcode)}:"):
                return attack_opcode
        return None

    def _resolve_attack_skill(
        self,
        read_str: str,
    ) -> tuple[SkillState | None, SkillDefinition | bool | None]:
        """Return the server-owned skill state, using False to reject forged casts."""
        skill_id = self._attack_skill_id(read_str)
        if skill_id <= 0:
            return None, None
        skill_state = self.store.state.skills.get(skill_id)
        skill_definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
        if skill_state is None or skill_definition is None:
            opcode = read_str.split(":", 1)[0]
            print(
                f"[combat] rejected skill account={self.account_name or '-'} "
                f"character={self.character.character_id} opcode={opcode} "
                f"skill={skill_id} learned={skill_state is not None} "
                f"defined={skill_definition is not None}",
                flush=True,
            )
            # Native Flash emits both an animation packet and an impact packet for
            # some skills. Keep the diagnostic for both phases, but do not stack
            # the same yellow rejection text twice on the player's screen.
            now = time.monotonic()
            last_skill_id, last_notice_at = getattr(
                self,
                "_last_missing_skill_notice",
                (0, 0.0),
            )
            if skill_id != last_skill_id or now - last_notice_at >= 1.0:
                self._send_system_chat("这个技能还没有学习。")
                self._last_missing_skill_notice = (skill_id, now)
            return None, False
        return skill_state, skill_definition

    def _client_attack_claims(
        self, read_str: str
    ) -> dict[int, tuple[int, bool, bool]]:
        """Return native client impact claims as object id -> damage, critical, alive."""
        attack_opcode = self._attack_impact_opcode(read_str)
        if attack_opcode is None:
            return {}
        fields = self._request_fields(read_str, attack_opcode)
        if len(fields) <= 12 or fields[12] == "-":
            return {}
        claims: dict[int, tuple[int, bool, bool]] = {}
        for raw_target in fields[12].split("@"):
            parts = raw_target.split("&")
            if len(parts) < 3:
                continue
            object_id = self._safe_int(parts[0], -1)
            damage_parts = parts[2].split("!", 1)[0].split("*", 1)
            if object_id < 0 or not damage_parts:
                continue
            damage = max(0, self._safe_int(damage_parts[0], 0))
            critical_raw = (
                self._safe_int(damage_parts[1], 0)
                if len(damage_parts) > 1
                else 0
            )
            critical = critical_raw == 1
            alive = parts[1].strip().lower() in {"1", "true"}
            claims[object_id] = (damage, critical, alive)
        return claims

    def _resolve_attack_targets(
        self,
        read_str: str,
        definition: SkillDefinition | None = None,
    ) -> list[MonsterState]:
        """Resolve every unique living monster ID from the attack payload in stable order."""
        targets: list[MonsterState] = []
        now = time.monotonic()
        skill_id = definition.skill_id if definition is not None else self._attack_skill_id(
            read_str
        )
        object_ids = self._attack_monster_target_ids(read_str)
        selected_cast_id: int | None = None
        expands_targets = bool(
            definition is not None
            and definition.multi_target
            and definition.target_type == 2
        )
        if expands_targets:
            cast_claims = [
                claim
                for object_id in object_ids
                for claim in self.pending_monster_hits.get(object_id, ())
                if claim.expires_at > now and claim.skill_id == skill_id
            ]
            if not cast_claims:
                cast_claims = [
                    claim
                    for claims in self.pending_monster_hits.values()
                    for claim in claims
                    if claim.expires_at > now and claim.skill_id == skill_id
                ]
            if cast_claims:
                selected_claim = min(
                    cast_claims,
                    key=lambda claim: (claim.created_at, claim.cast_id),
                )
                selected_cast_id = selected_claim.cast_id
                object_ids.extend(
                    object_id
                    for object_id, claims in self.pending_monster_hits.items()
                    if object_id not in object_ids
                    and any(
                        claim.skill_id == skill_id
                        and claim.expires_at > now
                        and claim.cast_id == selected_cast_id
                        for claim in claims
                    )
                )

        for object_id in object_ids:
            monster = self.monsters.get(object_id)
            if monster is None or monster.hp <= 0:
                continue
            monster_x, monster_y = self._monster_render_position(monster)
            maximum_distance = (
                definition.effect_range(
                    self._effective_skill_level(
                        self.store.state.skills.get(definition.skill_id)
                    )
                )
                if definition is not None
                and self.store.state.skills.get(definition.skill_id) is not None
                else self.PLAYER_ATTACK_DISTANCE
            )
            if not expands_targets:
                maximum_distance += self.PLAYER_ATTACK_SYNC_TOLERANCE
            claims = [
                claim
                for claim in self.pending_monster_hits.get(object_id, ())
                if claim.expires_at > now
            ]
            matching_claim = next(
                (
                    claim
                    for claim in claims
                    if claim.skill_id == skill_id
                    and (
                        selected_cast_id is None
                        or claim.cast_id == selected_cast_id
                    )
                ),
                None,
            )
            cast_claimed = matching_claim is not None
            if selected_cast_id is not None and not cast_claimed:
                # Once an AOE cast snapshot exists, impact-time movement cannot
                # add a monster that was outside the authored radius at cast time.
                continue
            training_target = (
                self.active_copy_id == self.XIULIAN_COPY_ID
                and self.character.map_id == self.XIULIAN_MAP_ID
                and object_id == self.XIULIAN_MONSTER_OBJECT_ID
            )
            if (
                not training_target
                and not cast_claimed
                and (monster_x - self.x) ** 2 + (monster_y - self.y) ** 2
                > maximum_distance**2
            ):
                continue
            targets.append(monster)
            if matching_claim is not None:
                claims.remove(matching_claim)
                if claims:
                    self.pending_monster_hits[object_id] = claims
                else:
                    self.pending_monster_hits.pop(object_id, None)
        return targets

    def handle_take_damage(self, read_str: str) -> None:
        """Ignore client hit claims; server-scheduled monster attacks settle damage."""

    def _active_skill_buff_value(self, *buff_types: CombatBuffType) -> float:
        """Sum live server-owned skill Buff percentages for the requested types."""
        now = int(time.time() * 1_000)
        requested = {op(buff_type) for buff_type in buff_types}
        return sum(
            float(payload.get("value_percent") or 0)
            for buff_type, payload in self.store.state.active_skill_buffs.items()
            if buff_type in requested
            and self._safe_int(payload.get("expires_at"), 0) > now
        )

    def _has_active_skill_buff(self, *buff_types: CombatBuffType) -> bool:
        """Return whether any requested Buff or Debuff is still authoritative."""
        now = int(time.time() * 1_000)
        requested = {op(buff_type) for buff_type in buff_types}
        return any(
            buff_type in requested
            and self._safe_int(payload.get("expires_at"), 0) > now
            for buff_type, payload in self.store.state.active_skill_buffs.items()
        )

    def _apply_skill_buff_rate(
        self,
        value: int,
        increases: tuple[CombatBuffType, ...],
        decreases: tuple[CombatBuffType, ...] = (),
    ) -> int:
        """Apply percentage Buff modifiers without mutating the persisted base value."""
        rate = self._active_skill_buff_value(*increases)
        rate -= self._active_skill_buff_value(*decreases)
        return max(1, round(value * max(0.0, 100.0 + rate) / 100.0))

    def _unscaled_current_attack(self) -> int:
        """Return actual attack from base stats, equipment, cultivation, and attached pet."""
        base_value = (
            self._base_attribute_bonuses()[CultivationAttribute.ATTACK]
            + self._equipped_attribute_bonus(EquipmentAttribute.ATTACK)
            + self._growth_attribute_bonuses()[CultivationAttribute.ATTACK]
            + self._crime_attribute_bonus("atk")
        )
        skill_rate = self._active_skill_buff_value(
            CombatBuffType.ADD_ATK,
            CombatBuffType.REDUCE_DEF_ADD_ATK,
            CombatBuffType.PET_ADD_ATK,
        ) - self._active_skill_buff_value(
            CombatBuffType.LOSE_EQ_ATK,
            CombatBuffType.REDUCE_ATK,
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.ATTACK),
            self._equipped_attribute_bonus(EquipmentAttribute.ATTACK_RATE),
            self._active_item_parameter("atk_rate"),
            self._family_flag_attr_rates().get("atk_rate", 0),
            skill_rate,
        ) + self._editor_buff_bonus("攻击")

    def _current_attack(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_attack())

    def _unscaled_current_defence(self) -> int:
        """Return actual defence from every implemented growth system."""
        base_value = (
            self._base_attribute_bonuses()[CultivationAttribute.DEFENCE]
            + self._equipped_attribute_bonus(EquipmentAttribute.DEFENCE)
            + self._growth_attribute_bonuses()[CultivationAttribute.DEFENCE]
            + self._crime_attribute_bonus("def")
        )
        skill_rate = self._active_skill_buff_value(
            CombatBuffType.ADD_DEF,
            CombatBuffType.PET_ADD_DEF,
        ) - self._active_skill_buff_value(
                CombatBuffType.REDUCE_DEF_ADD_ATK,
                CombatBuffType.LOSE_EQ_DEF,
                CombatBuffType.REDUCE_DEF,
        )
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.DEFENCE),
            self._active_item_parameter("def_rate"),
            self._family_flag_attr_rates().get("def_rate", 0),
            skill_rate,
        ) + self._editor_buff_bonus("防御")

    def _current_defence(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_defence())

    def _unscaled_current_critical(self) -> int:
        """Return actual critical value from equipment, cultivation, and attached pet."""
        base_value = (
            self._base_attribute_bonuses()[CultivationAttribute.CRITICAL]
            + self._equipped_attribute_bonus(EquipmentAttribute.CRITICAL)
            + self._growth_attribute_bonuses()[CultivationAttribute.CRITICAL]
        )
        skill_rate = self._active_skill_buff_value(
            CombatBuffType.ADD_BSK,
            CombatBuffType.PET_ADD_BSK,
        ) - self._active_skill_buff_value(CombatBuffType.REDUCE_BSK)
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._equipped_myth_attribute_rate(EquipmentAttribute.CRITICAL),
            self._active_item_parameter("bsk_rate"),
            skill_rate,
        ) + self._editor_buff_bonus("暴击")

    def _current_critical(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_critical())

    def _unscaled_current_attack_speed(self) -> int:
        """Return attack speed from the player and the currently attached pet."""
        base_value = (
            160
            + self._equipped_attribute_bonus(EquipmentAttribute.ATTACK_SPEED)
            + self._growth_attribute_bonuses()[CultivationAttribute.ATTACK_SPEED]
            + self._attached_pet_speed_bonus(
                PetSpeedField.ATTACK,
                EquipmentAttribute.ATTACK_SPEED,
            )
        )
        skill_rate = self._active_skill_buff_value(
            CombatBuffType.ADD_ATK_SPEED,
            CombatBuffType.PET_ADD_ATK_SPEED,
        ) - self._active_skill_buff_value(CombatBuffType.REDUCE_ATK_SPEED)
        return self._apply_independent_percentage_bonuses(
            base_value,
            self._active_item_parameter("atkspeed_rate"),
            skill_rate,
        )

    def _current_attack_speed(self) -> int:
        return self._scale_edo_stat(self._unscaled_current_attack_speed())

    def _current_attack_rate(self) -> int:
        """Return the equipped percentage attack bonus from original secret seals."""
        return round(
            self._equipped_attribute_bonus(EquipmentAttribute.ATTACK_RATE)
            + self._active_skill_buff_value(
                CombatBuffType.ADD_ATK,
                CombatBuffType.REDUCE_DEF_ADD_ATK,
                CombatBuffType.PET_ADD_ATK,
            )
            - self._active_skill_buff_value(
                CombatBuffType.LOSE_EQ_ATK,
                CombatBuffType.REDUCE_ATK,
            )
        )

    def _current_ignore_defence(self) -> int:
        """Return the equipped percentage of monster defence ignored by attacks."""
        return round(
            self._equipped_attribute_bonus(EquipmentAttribute.IGNORE_DEFENCE)
            + self._active_skill_buff_value(CombatBuffType.IGNORE_DEF)
        )

    def _current_damage_reflect(self) -> int:
        """Return combined secret-seal and cultivation reflected-damage percentage."""
        return (
            self._equipped_attribute_bonus(EquipmentAttribute.DAMAGE_REFLECT)
            + self._growth_attribute_bonuses()[CultivationAttribute.DAMAGE_REFLECT]
            + round(self._active_skill_buff_value(CombatBuffType.DAMAGE_REFLECT))
        )

    def _current_damage_reduce(self) -> int:
        """Return combined secret-seal and cultivation damage-reduction percentage."""
        return (
            self._equipped_attribute_bonus(EquipmentAttribute.DAMAGE_REDUCE)
            + self._growth_attribute_bonuses()[CultivationAttribute.DAMAGE_REDUCE]
            + round(self._active_skill_buff_value(CombatBuffType.DAMAGE_REDUCE))
        )

    def _yata_mirror_resistance_percent(
        self,
        attack: SkillDefinition | None,
    ) -> int:
        """Apply the authored 10%/20% reduction to matching profession ninjutsu."""
        mirror = self._equipped_yata_mirror()
        if mirror is None or attack is None:
            return 0
        skill_element = attack.skill_id // 1_000_000
        if (
            skill_element not in YATA_RESISTANCE_NAMES
            or skill_element != self.store.state.yata_resistance_element
        ):
            return 0
        return 20 if mirror.item_id == 65_000_002 else 10

    def _passive_skill_attribute_bonuses(self) -> dict[str, int]:
        """Apply common passive skill type_attr values to the live character stats."""
        section = GAME_DATA_CATALOG._get_skill_section("000").get("skill")
        if not isinstance(section, dict):
            return {}
        result: dict[str, int] = {}
        for skill in self.store.state.skills.values():
            raw_skill = section.get(f"{skill.skill_id:07d}")
            info = raw_skill.get("info") if isinstance(raw_skill, dict) else None
            type_attribute = info.get("type_attr") if isinstance(info, dict) else None
            if not isinstance(type_attribute, dict):
                continue
            attribute_name = str(type_attribute.get("type") or "").lower()
            if attribute_name not in {attribute.value for attribute in CultivationAttribute}:
                continue
            try:
                value_level = float(type_attribute.get("valueLevel") or 0)
            except (TypeError, ValueError):
                continue
            result[attribute_name] = result.get(attribute_name, 0) + int(
                value_level * self._effective_skill_level(skill)
            )
        return result

    def _passive_skill_effect_value(self, effect_type: str) -> int:
        """Sum one authored type_attr effect across the character's learned passives."""
        section = GAME_DATA_CATALOG._get_skill_section("000").get("skill")
        if not isinstance(section, dict):
            return 0
        result = 0.0
        for skill in self.store.state.skills.values():
            raw_skill = section.get(f"{skill.skill_id:07d}")
            info = raw_skill.get("info") if isinstance(raw_skill, dict) else None
            type_attribute = info.get("type_attr") if isinstance(info, dict) else None
            if (
                not isinstance(type_attribute, dict)
                or str(type_attribute.get("type") or "").lower() != effect_type
            ):
                continue
            try:
                value_level = float(type_attribute.get("valueLevel") or 0)
            except (TypeError, ValueError):
                continue
            result += value_level * self._effective_skill_level(skill)
        return max(0, round(result))

    def _effective_skill_level(self, skill: SkillState) -> int:
        """Apply the same Eight Gates level bonus that Flash receives through stat 39/40."""
        special_bonus = max(
            self._special_skill_level_bonus(StatType.ADD_JOB_SKILL_LEVEL),
            self._special_skill_level_bonus(StatType.ADD_WORLD_SKILL_LEVEL),
        )
        return max(
            1,
            skill.level
            + self._mai_skill_level_bonus()
            + special_bonus
            + self._equipped_skill_gem_bonus(skill.skill_id),
        )

    def _special_skill_level_bonus(self, stat_type: StatType) -> int:
        """Sum equipped 灵器/忍具 authored job/world skill bonuses (stats 39/40)."""
        total = 0
        for slot in (EquipmentPosition.LING_QI, EquipmentPosition.REN_JU):
            item = self.store.state.inventory.get(op(slot))
            if item is not None:
                total += self._equipment_attribute_total(item, op(stat_type))
        return total

    def _derived_combat_stats(self) -> dict[StatType, int]:
        """Build every secondary stat consumed by character and skill calculations."""
        growth = self._growth_attribute_bonuses()
        return {
            StatType.MAX_HP: self._current_max_hp(),
            StatType.MAX_MP: self._current_max_mp(),
            StatType.ATTACK: self._current_attack(),
            StatType.DEFENCE: self._current_defence(),
            StatType.CRITICAL: self._current_critical(),
            StatType.EVASION: self._current_evasion(),
            StatType.ATTACK_SPEED: self._current_attack_speed(),
            StatType.WALK_SPEED: self._current_walk_speed(),
            StatType.ANQI_TRIGGER: growth[CultivationAttribute.ANQI_TRIGGER],
            StatType.ADD_JOB_SKILL_LEVEL: growth[CultivationAttribute.JOB_SKILL_LEVEL],
            StatType.ADD_WORLD_SKILL_LEVEL: growth[CultivationAttribute.WORLD_SKILL_LEVEL],
        }

    def _client_base_combat_stats(self) -> dict[StatType, int]:
        """Send authoritative totals; Nya displays these values without adding gear locally."""
        growth = self._growth_attribute_bonuses()
        stats = {
            StatType.MAX_HP: self._current_max_hp(),
            StatType.MAX_MP: self._current_max_mp(),
            StatType.ATTACK: self._current_attack(),
            StatType.DEFENCE: self._current_defence(),
            StatType.CRITICAL: self._current_critical(),
            StatType.EVASION: self._current_evasion(),
            StatType.ATTACK_SPEED: self._current_attack_speed(),
            StatType.WALK_SPEED: self._current_walk_speed(),
            StatType.DAMAGE_REFLECT: self._current_damage_reflect(),
            StatType.DAMAGE_REDUCE: self._current_damage_reduce(),
            StatType.IGNORE_DEF: self._current_ignore_defence(),
        }
        stats.update({
            # These effects have dedicated CocoStatType fields; include cultivation plus
            # both the opened Totsuka sword and the awakened RenJu tool bonus.
            StatType.ANQI_TRIGGER: growth[CultivationAttribute.ANQI_TRIGGER],
            StatType.ADD_JOB_SKILL_LEVEL: (
                growth[CultivationAttribute.JOB_SKILL_LEVEL]
                + self._special_skill_level_bonus(StatType.ADD_JOB_SKILL_LEVEL)
            ),
            StatType.ADD_WORLD_SKILL_LEVEL: (
                growth[CultivationAttribute.WORLD_SKILL_LEVEL]
                + self._special_skill_level_bonus(StatType.ADD_WORLD_SKILL_LEVEL)
            ),
        })
        return stats

    def _editor_buff_bonus(self, stat_name: str) -> int:
        now = time.monotonic()
        expired = [buff_id for buff_id, (due_at, _) in self.editor_buffs.items() if due_at and due_at <= now]
        for buff_id in expired:
            self.editor_buffs.pop(buff_id, None)
        total = 0.0
        for _, config in self.editor_buffs.values():
            for modifier in config.get("modifiers", []):
                if isinstance(modifier, dict) and modifier.get("stat") == stat_name:
                    total += float(modifier.get("value") or 0)
        return round(total)

    def _apply_editor_buff(self, buff_id: str) -> None:
        config = EDITOR_RUNTIME.entity("buffs", buff_id)
        if not config or config.get("enabled") is not True:
            return
        duration = max(0, self._safe_int(config.get("durationSeconds"), 0))
        self.editor_buffs[buff_id] = (time.monotonic() + duration if duration else 0.0, config)
        text = str(config.get("startText") or "")
        if text:
            self._send_character_notice(text)
        self._send_all_stats()

    def handle_skill_change(self, read_str: str) -> None:
        """Learn a common passive or job skill and refresh derived attributes."""
        fields = self._request_fields(read_str, ClientOpcode.SKILL_CHANGE)
        if len(fields) < 2:
            return
        try:
            action = SkillChangeAction(self._safe_int(fields[0], -1))
        except ValueError:
            return
        skill_id = self._safe_int(fields[1], 0)
        definition = GAME_DATA_CATALOG.get_skill_definition(skill_id)
        if definition is None or not (
            skill_id < 10_000
            or skill_id in COMMON_PROBABILITY_SKILL_IDS
            or skill_id // 10_000 == self.character.job
        ):
            return
        if action == SkillChangeAction.LEARN:
            self._learn_skill(definition)
        elif action == SkillChangeAction.UPGRADE:
            self._upgrade_skill(definition)

    def _send_item_cooldown(self, item_id: int, cool_type: int, seconds: int) -> None:
        """Replay the original item-specific cooldown contract."""
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.ITEM_COOLDOWN,
                struct.pack("<iii", item_id, cool_type, seconds),
            )
            return
        self.send_text(
            f"{op(ServerOpcode.ITEM_COOLDOWN)}:{item_id}:{cool_type}:{seconds}"
        )

    def _learn_skill(
        self,
        definition: SkillDefinition,
        selected_slot: int | None = None,
    ) -> None:
        """Consume the configured book and create a level-one persisted skill."""
        with self.store.lock:
            if definition.skill_id in self.store.state.skills:
                self._send_character_notice("该忍术已经学会，无需重复使用技能书。")
                return
            if self.character.level < definition.required_level:
                self._send_system_chat(f"需要达到 {definition.required_level} 级才能学习。")
                return
            requirement_error = self._skill_requirement_error(definition)
            if requirement_error:
                self._send_character_notice(requirement_error)
                return
            consumed_item: InventoryItem | None = None
            removed = False
            if definition.book_item_id > 0:
                if selected_slot is None:
                    consumed_item, removed = self._consume_bag_item(definition.book_item_id)
                else:
                    consumed_item, removed = self._consume_bag_slot(
                        selected_slot,
                        definition.book_item_id,
                    )
                if consumed_item is None:
                    self._send_system_chat("背包里没有学习这个技能所需的技能书。")
                    return
            skill = SkillState(skill_id=definition.skill_id)
            self.store.state.skills[skill.skill_id] = skill
            self.store.save()
        if consumed_item is not None:
            if removed:
                self._send_inventory_clear(consumed_item.slot, InventoryType.BAG)
            else:
                self._send_inventory_update(consumed_item, from_drop=0)
        self._send_skill_update(skill)
        self._send_all_stats()
        book = (
            GAME_DATA_CATALOG.get_item_definition(definition.book_item_id)
            if definition.book_item_id > 0
            else None
        )
        skill_name = book.name if book is not None else "未知忍术"
        for suffix in ("技能书", "忍术书", "秘籍"):
            if skill_name.endswith(suffix):
                skill_name = skill_name[: -len(suffix)]
                break
        if self._is_high_level_skill(definition):
            self._broadcast_system_chat(
                f"[系统]{self.character.name}学习到了高级忍术【{skill_name}】！"
            )
        else:
            self._send_character_notice(f"成功学会忍术【{skill_name}】。")

    def _skill_requirement_error(self, definition: SkillDefinition) -> str:
        """Return the first unmet original skill-open requirement."""
        # This client never evaluates info.open.reqSkill. Its authored values
        # (1001010/1001011) do not identify any skill template, so treating them
        # as IDs makes otherwise valid job skills impossible to learn.
        # The four project-authored special skills use real template IDs and
        # therefore enforce their two explicit prerequisite chains here.
        project_prerequisite = self._project_skill_prerequisite(
            definition.skill_id
        )
        if (
            project_prerequisite > 0
            and project_prerequisite not in self.store.state.skills
        ):
            return "请先学习前置特别忍术。"
        current_mai_list = self._current_mai_list_id()
        opened_mai = (
            current_mai_list * 8
            + self._mai_completed_gate_count(current_mai_list)
        )
        if opened_mai < definition.required_mai:
            return f"需要开通 {definition.required_mai} 个八门穴位。"
        xielunyan_stage = max(
            0,
            self.store.state.progression.stages.get("写轮眼", 0),
        )
        if xielunyan_stage < definition.required_xielunyan:
            return f"需要写轮眼达到 {definition.required_xielunyan} 阶。"
        lunhuiyan_stage = self._cultivation_stage("轮眼", 8)
        for required_stage in range(1, 9):
            stage_data = GAME_DATA_CATALOG.get_cultivation_stage(
                "LunHuiYan",
                required_stage,
            )
            raw_skills = str(stage_data.get("skills") or "")
            stage_skills = {
                self._safe_int(value, 0)
                for value in re.findall(r"\d+", raw_skills)
            }
            if definition.skill_id not in stage_skills:
                continue
            if lunhuiyan_stage < required_stage:
                stage_name = str(stage_data.get("name") or f"第 {required_stage} 道")
                return f"需要先解锁轮回六道的{stage_name}。"
            break
        family_contribution = self.store.state.progression.family_contribution
        if family_contribution < definition.required_family_contribution:
            return f"需要家族贡献 {definition.required_family_contribution}。"
        return ""

    def _upgrade_skill(self, definition: SkillDefinition) -> None:
        """Raise a skill after paying coins and the mastery-adjusted essence cost."""
        if definition.skill_id in NON_UPGRADABLE_BOND_SKILL_IDS:
            self._send_character_notice("羁绊忍术随羁绊阶段解锁，不能手动升级。")
            return
        with self.store.lock:
            skill = self.store.state.skills.get(definition.skill_id)
            if skill is None:
                self._send_system_chat("请先学习这个技能。")
                return
            max_level = len(EXP_BY_LEVEL) - 1
            if skill.level >= max_level:
                self._send_system_chat("角色等级不足，暂时不能继续升级这个技能。")
                return
            next_level = skill.level + 1
            if self.character.level < next_level:
                self._send_system_chat(f"角色需要达到 {next_level} 级才能升级这个技能。")
                return
            money_cost, mastery_required = definition.upgrade_requirements(next_level)
            if money_cost <= 0 or mastery_required <= 0:
                return
            current_mastery = max(0, min(skill.master_level, mastery_required))
            essence_cost = mastery_required - current_mastery
            if self.character.zq < essence_cost:
                self._send_system_chat(
                    f"查克拉精华不足，还需要 {essence_cost}点。"
                )
                return
            if self.store.state.money < money_cost:
                self._send_system_chat("金币不足，无法升级技能。")
                return
            self.store.state.money -= money_cost
            self.character.zq -= essence_cost
            skill.level += 1
            skill.master_level = 0
            self.store.save()
        self._send_skill_update(skill)
        self._send_stats(
            {
                StatType.MONEY: self.store.state.money,
                StatType.ZQ: self.character.zq,
            }
        )
        self._send_all_stats()

    def _send_skill_update(self, skill: SkillState) -> None:
        """Update one skill using SkillInfo.decode2's three ampersand fields."""
        self.send_text(
            f"{op(ServerOpcode.UPDATE_SKILLS)}:"
            f"{skill.skill_id}&{skill.level}&{skill.master_level}"
        )
        # 忍术总层数决定别人头顶那枚境界图标（Character.setTotalSkillLevel）。
        self._broadcast_display_skill_level()

    def _an_qi_mastery(self, stage: int, level: int) -> tuple[int, int]:
        """Return current and maximum mastery for one authored shuriken level."""
        level_config = GAME_DATA_CATALOG.get_cultivation_stage("AnQi", stage).get("levels")
        level_data = level_config.get(str(level), {}) if isinstance(level_config, dict) else {}
        maximum = max(1, self._safe_int(level_data.get("master_max"), 5_000))
        current = min(
            maximum,
            max(0, self.store.state.progression.stage_progress.get("手里剑", 0)),
        )
        return current, maximum

    def _switch_yata_resistance(self, fields: list[str]) -> None:
        mirror = self._equipped_yata_mirror()
        if mirror is None:
            self._send_character_notice("请先装备八咫镜，再切换属性抗性。")
            return
        requested = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
        if requested == 0:
            current = self.store.state.yata_resistance_element
            try:
                index = YATA_RESISTANCE_CYCLE.index(current)
            except ValueError:
                index = -1
            requested = YATA_RESISTANCE_CYCLE[
                (index + 1) % len(YATA_RESISTANCE_CYCLE)
            ]
        if requested not in YATA_RESISTANCE_NAMES:
            self._send_character_notice("八咫镜属性抗性参数无效。")
            return
        with self.store.lock:
            self.store.state.yata_resistance_element = requested
            self.store.save()

    @staticmethod
    def _is_ultimate_skill_fragment(item_id: int) -> bool:
        """`SHOP_QUICKSALE_TIPS` rule 4: a fragment that builds an 奥义 book stays in the bag."""
        recipe = GAME_DATA_CATALOG.skill_fragment_recipe(item_id)
        book = GAME_DATA_CATALOG.get_item_definition(recipe[0]) if recipe else None
        if book is None:
            return True  # Unrecognised recipe -> refuse to sell rather than eat a player's scroll.
        return "奥义" in book.description.translate(SIMPLIFIED_TRANSLATION)

    def _send_original_player_attack_text(self, fields: list[str]) -> bool:
        """Encode relayed PlayerAttackInfo so native peers see every player skill."""
        if len(fields) < 17:
            return False
        players = () if fields[13] == "-" else fields[13].split("@")
        monsters = () if fields[14] == "-" else fields[14].split("@")
        tag_text = ":".join(fields[17:]) if len(fields) > 17 else "null"
        tag: Any = None
        if tag_text not in {"", "-", "0", "null"}:
            try:
                tag = json.loads(tag_text)
            except (ValueError, json.JSONDecodeError):
                tag = None
        self.send_original_packet(
            ServerOpcode.PLAYER_ATTACK,
            self._player_attack_packet_body(
                character_id=self._safe_int(fields[1], 0),
                attack=self._safe_int(fields[2], 0),
                defence=self._safe_int(fields[3], 0),
                critical=self._safe_int(fields[4], 0),
                evasion=self._safe_int(fields[5], 0),
                stance=self._safe_int(fields[6], 0),
                direction=self._safe_int(fields[7], 0),
                # Nya's captured PLAYER_ATTACK requests and broadcasts always
                # carry zero here.  Do not let one client's local playback
                # value alter another player's attack animation speed.
                speed=0,
                skill_id=self._safe_int(fields[9], 0),
                skill_level=max(1, self._safe_int(fields[10], 1)),
                x=self._safe_int(fields[11], 0),
                y=self._safe_int(fields[12], 0),
                players=(self._safe_int(value, 0) for value in players),
                monsters=(self._safe_int(value, 0) for value in monsters),
                tag=tag,
            ),
        )
        return True

    def _send_original_ninja_3v3_text(self, fields: list[str]) -> bool:
        """Encode the Nya 2343 responses with the native little-endian contract."""
        if len(fields) < 2:
            return False
        action = self._safe_int(fields[1], -1)
        body = bytearray(struct.pack("<B", action & 0xFF))

        def ints(start: int, count: int) -> list[int]:
            return [self._safe_int(value, 0) for value in fields[start : start + count]]

        def member_payload(row: list[str]) -> bytes:
            row = row + ["0"] * max(0, 10 - len(row))
            return b"".join(
                (
                    struct.pack("<ii", self._safe_int(row[0], 0), self._safe_int(row[1], 0)),
                    self._original_utf(row[2]),
                    struct.pack(
                        "<ii",
                        self._safe_int(row[3], 0),
                        self._safe_int(row[4], 0),
                    ),
                    self._original_utf(row[5]),
                    struct.pack(
                        "<iiBB",
                        self._safe_int(row[6], 0),
                        self._safe_int(row[7], 0),
                        self._safe_int(row[8], 0) & 0xFF,
                        self._safe_int(row[9], 0) & 0xFF,
                    ),
                )
            )

        if action == 0 and len(fields) >= 40:
            body.extend(struct.pack("<BBii", *ints(2, 4)))
            for index in (6, 7, 8, 9, 10):
                body.extend(self._original_utf(fields[index]))
            body.extend(struct.pack("<Bi", self._safe_int(fields[11], 0) & 0xFF, self._safe_int(fields[12], 0)))
            body.extend(self._original_utf(fields[13]))
            body.extend(struct.pack("<iBiBii", self._safe_int(fields[14], 0), self._safe_int(fields[15], 0) & 0xFF, self._safe_int(fields[16], 0), self._safe_int(fields[17], 0) & 0xFF, self._safe_int(fields[18], 0), self._safe_int(fields[19], 0)))
            body.extend(struct.pack("<8i", *ints(20, 8)))
            body.extend(struct.pack("<i", self._safe_int(fields[28], 0)))
            body.extend(self._original_utf(fields[29]))
            body.extend(struct.pack("<i", self._safe_int(fields[30], 0)))
            member_rows = [] if fields[32] in {"", "-"} else [row.split("&") for row in fields[32].split("@")]
            body.extend(struct.pack("<i", len(member_rows)))
            for row in member_rows:
                body.extend(member_payload(row))
            other_rows = [] if fields[34] in {"", "-"} else [row.split("&") for row in fields[34].split("@")]
            body.extend(struct.pack("<i", len(other_rows)))
            for row in other_rows:
                row = row + ["0"] * max(0, 9 - len(row))
                body.extend(struct.pack("<i", self._safe_int(row[0], 0)))
                body.extend(self._original_utf(row[1]))
                body.extend(struct.pack("<ii", self._safe_int(row[2], 0), self._safe_int(row[3], 0)))
                body.extend(self._original_utf(row[4]))
                body.extend(struct.pack("<ii", self._safe_int(row[5], 0), self._safe_int(row[6], 0)))
                body.extend(self._original_utf(row[7]))
                body.extend(struct.pack("<B", self._safe_int(row[8], 0) & 0xFF))
            reward_count = self._safe_int(fields[35], 0)
            body.extend(struct.pack("<i", max(0, reward_count)))
            reward_offset = 36
            for index in range(max(0, reward_count)):
                row = fields[reward_offset + index].split("&")
                row = row + ["0"] * max(0, 9 - len(row))
                body.extend(struct.pack("<i", self._safe_int(row[0], 0)))
                body.extend(self._original_utf(row[1]))
                body.extend(self._original_utf(row[2]))
                body.extend(struct.pack("<6i", *[self._safe_int(value, 0) for value in row[3:9]]))
            team_size_index = reward_offset + reward_count
            body.extend(struct.pack("<i", self._safe_int(fields[team_size_index], 3)))
            claim_count_index = team_size_index + 1
            claim_count = self._safe_int(fields[claim_count_index], 0) if len(fields) > claim_count_index else 0
            body.extend(struct.pack("<i", max(0, claim_count)))
            for index in range(max(0, claim_count)):
                row = fields[claim_count_index + 1 + index].split("&")
                row = row + ["0", "1"]
                body.extend(struct.pack("<3i", *[self._safe_int(value, 0) for value in row[:3]]))
            trailer_index = claim_count_index + 1 + claim_count
            body.extend(self._original_utf(fields[trailer_index] if len(fields) > trailer_index else "未配置"))
            body.extend(struct.pack("<B", self._safe_int(fields[trailer_index + 1], 0) & 0xFF if len(fields) > trailer_index + 1 else 0))
        elif action == 1 and len(fields) >= 4:
            body.extend(struct.pack("<ii", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
            body.extend(self._original_utf(fields[4] if len(fields) > 4 else ""))
        elif action == 2 and len(fields) >= 4:
            body.extend(struct.pack("<ii", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0)))
        elif action == 3 and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
        elif action in {4, 5}:
            # Battle packets are emitted by the legacy combat loop only after
            # both parties are accepted; preserve the exact client decoder
            # shape for the new panel as well.
            start = 2
            if action == 4:
                if len(fields) < 8:
                    return False
                body.extend(struct.pack("<5i", *ints(start, 5)))
                row_start = 7
            else:
                if len(fields) < 7:
                    return False
                body.extend(struct.pack("<3i", *ints(start, 3)))
                row_start = 5
            rows = [] if fields[row_start] in {"", "-"} else [row.split("&") for row in fields[row_start].split("@")]
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                row = row + ["0"] * max(0, 6 - len(row))
                body.extend(struct.pack("<i", self._safe_int(row[0], 0)))
                body.extend(self._original_utf(row[1]))
                body.extend(struct.pack("<4i", *[self._safe_int(value, 0) for value in row[2:6]]))
            body.extend(self._original_utf(fields[row_start + 1] if len(fields) > row_start + 1 else "战队一"))
            body.extend(self._original_utf(fields[row_start + 2] if len(fields) > row_start + 2 else "战队二"))
        elif action == 10 and len(fields) >= 3:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            rows = [] if len(fields) < 4 or fields[3] in {"", "-"} else [row.split("&") for row in fields[3].split("@")]
            for row in rows:
                row = row + ["0"] * max(0, 10 - len(row))
                body.extend(struct.pack("<ii", self._safe_int(row[0], 0), self._safe_int(row[1], 0)))
                body.extend(self._original_utf(row[2]))
                body.extend(struct.pack("<ii", self._safe_int(row[3], 0), self._safe_int(row[4], 0)))
                body.extend(self._original_utf(row[5]))
                body.extend(struct.pack("<B i B B", self._safe_int(row[6], 0) & 0xFF, self._safe_int(row[7], 0), self._safe_int(row[8], 0) & 0xFF, self._safe_int(row[9], 0) & 0xFF))
        elif action == 11 and len(fields) >= 7:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            body.extend(self._original_utf(fields[3]))
            body.extend(struct.pack("<i", self._safe_int(fields[4], 0)))
            body.extend(self._original_utf(fields[5]))
            body.extend(struct.pack("<i", self._safe_int(fields[6], 30)))
        elif action == 12 and len(fields) >= 6:
            body.extend(struct.pack("<i", self._safe_int(fields[2], 0)))
            body.extend(self._original_utf(fields[3]))
            body.extend(struct.pack("<i", self._safe_int(fields[4], 0)))
            rows = [] if fields[5] in {"", "-"} else [row.split("&") for row in fields[5].split("@")]
            body.extend(struct.pack("<i", len(rows)))
            for row in rows:
                body.extend(member_payload(row))
        elif action == 14 and len(fields) >= 4:
            body.extend(struct.pack("<iB", self._safe_int(fields[2], 0), self._safe_int(fields[3], 0) & 0xFF))
        elif action == 15:
            body.extend(self._original_utf(fields[2] if len(fields) > 2 else "常驻赛季"))
            body.extend(self._original_utf(fields[3] if len(fields) > 3 else "刚刚"))
            body.extend(struct.pack("<4i", 0, 0, 0, 0))
            body.extend(struct.pack("<i", 0))
        elif action == 16:
            body.extend(struct.pack("<Bi", 0, 0))
            body.extend(self._original_utf("常驻赛季"))
            body.extend(self._original_utf("未配置"))
            body.extend(struct.pack("<3iBiBBi", 3, 0, 0, 0, 0, 0, 0, 0))
            body.extend(self._original_utf(""))
            body.extend(struct.pack("<2i", 0, 0))
        else:
            return False
        self.send_original_packet(ServerOpcode.NINJA_3V3_ACTION, bytes(body))
        return True
