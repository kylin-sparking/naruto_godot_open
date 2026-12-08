"""The shops: cash shop, NPC shops, stalls and recharge.

Methods of the session, moved here unchanged (see split_session.py); `FakeFlashSession` inherits ShopMixin."""
from __future__ import annotations

import random
import struct
import time
from dataclasses import asdict
from datetime import date, datetime
from game_data_catalog import CashShopCategory, EquipmentPosition, GAME_DATA_CATALOG, SIMPLIFIED_TRANSLATION, StatType
from game_entities import InventoryItem, PetPosition
from protocol import ClientOpcode, ServerOpcode, op
from server_support import (
    AuctionLot,
    BeginUiEffect,
    InventoryType,
    ItemCodecType,
    NYA208_CASH_CATALOG,
    NYA208_MERCHANT_CATALOG,
    PetResponseAction,
    ShopAction,
    ShopConfirmCode,
    StallListing,
    StallState,
    _item_stack_limit,
    build_original_object_buffer,
    cash_shop_row_override,
    editor_shop_override,
    equipment_plus_attribute_count,
)
from typing import Any, Iterable

FakeFlashSession = None          # set by fake_flash_server as soon as the class exists (these methods name it at run time)


class ShopMixin:
    def handle_auction_action(self, read_str: str) -> None:
        """Guard the dormant native auction listing path with ownership rules."""
        fields = self._request_fields(read_str, ClientOpcode.AUCTION_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action != 1 or len(fields) < 2:
            return
        bag_slot = self._safe_int(fields[1], 0)
        item = self.store.state.inventory.get(bag_slot)
        if item is None or bag_slot <= 0:
            return
        if not self._item_can_leave_owner(item):
            self._send_dynamic_info("绑定物品和任务物品不能拍卖。")
            return
        # Nya 2.0.8 exposes request methods but does not install an auction
        # response processor. Do not escrow an item into an unreachable listing.
        self._send_dynamic_info("当前客户端未开放拍卖行，请使用交易或摆摊。")

    def handle_auction_action(self, read_str: str) -> None:
        """Run the native auction house with globally persisted item and bid escrow."""
        fields = self._request_fields(read_str, ClientOpcode.AUCTION_ACTION)
        if not fields or self.hub is None:
            return
        action = self._safe_int(fields[0], -1)
        self._refresh_auction_states()
        if action == 0:
            self._send_auction_snapshot()
        elif action == 1 and len(fields) >= 6:
            self._list_auction_item(*(self._safe_int(value, 0) for value in fields[1:6]))
        elif action == 2 and len(fields) >= 3:
            self._bid_auction_lot(
                self._safe_int(fields[1], 0), self._safe_int(fields[2], 0)
            )
        elif action == 3 and len(fields) >= 2:
            self._claim_auction_lot(self._safe_int(fields[1], 0))
        elif action == 4 and len(fields) >= 2:
            self._cancel_auction_lot(self._safe_int(fields[1], 0))

    def _refresh_auction_states(self) -> None:
        if self.hub is None:
            return
        now = int(time.time())
        changed = False
        with self.hub.lock:
            for lot in self.hub.auction_lots.values():
                if lot.state == 0 and now >= lot.preview_end_at:
                    lot.state = 1
                    changed = True
                if lot.state == 1 and now >= lot.bid_end_at:
                    lot.state = 2 if lot.highest_bidder_id > 0 else 3
                    changed = True
            if changed:
                self.hub.persist_auctions()

    def _auction_lot_payload(self, lot: AuctionLot) -> bytes:
        is_equip = GAME_DATA_CATALOG.is_equipment_item(lot.item.item_id)
        return b"".join(
            (
                struct.pack("<iBi", lot.lot_id, lot.state, lot.seller_id),
                self._original_utf(lot.seller_name),
                struct.pack("<i", lot.highest_bidder_id),
                self._original_utf(lot.highest_bidder_name),
                struct.pack(
                    "<7i",
                    lot.min_bid,
                    lot.current_bid,
                    lot.increment,
                    lot.preview_duration,
                    lot.bid_duration,
                    lot.preview_end_at,
                    lot.bid_end_at,
                ),
                self._original_utf(lot.item_name),
                struct.pack("<iB", lot.item_count, int(is_equip)),
                # AuctionLotInfo decodes CocoItem/CocoEquip directly and does
                # not consume ItemCodec's leading type byte.
                self._original_item_payload(lot.item)[1:],
            )
        )

    def _send_auction_snapshot(self) -> None:
        if self.hub is None:
            return
        self._refresh_auction_states()
        with self.hub.lock:
            lots = sorted(self.hub.auction_lots.values(), key=lambda row: row.lot_id)
        if self.wire_mode == "original":
            body = bytearray(struct.pack("<iii", 0, int(time.time()), len(lots)))
            for lot in lots:
                body.extend(self._auction_lot_payload(lot))
            self.send_original_packet(ServerOpcode.AUCTION_ACTION, bytes(body))
        else:
            self.send_text(f"{op(ServerOpcode.AUCTION_ACTION)}:0:{len(lots)}")

    def _broadcast_auction_snapshot(self) -> None:
        if self.hub is None:
            return
        with self.hub.lock:
            sessions = [
                session
                for session in self.hub.sessions_by_character.values()
                if session.entered_game
            ]
        for session in sessions:
            session._send_auction_snapshot()

    def _list_auction_item(
        self,
        bag_slot: int,
        quantity: int,
        min_bid: int,
        preview_seconds: int,
        bid_duration: int,
    ) -> None:
        quantity = max(1, quantity)
        min_bid = max(1, min_bid)
        preview_seconds = max(60, min(48 * 3600, preview_seconds))
        bid_duration = max(10, min(3600, bid_duration))
        now = int(time.time())
        with self.hub.lock, self.store.lock:
            item = self.store.state.inventory.get(bag_slot)
            invalid = (
                item is None
                or not self._item_can_leave_owner(item)
                or quantity > item.quantity
                or self.store.state.cash_money < 500
                or (GAME_DATA_CATALOG.is_equipment_item(item.item_id) and quantity != 1)
            )
            if invalid:
                self._send_dynamic_info("物品不可交易、数量不足或元宝不足。")
                return
            escrow = self._clone_escrow_item(item, quantity)
            item.quantity -= quantity
            removed = item.quantity <= 0
            if removed:
                self.store.state.inventory.pop(bag_slot, None)
            self.store.state.cash_money -= 500
            definition = GAME_DATA_CATALOG.get_item_definition(escrow.item_id)
            lot_id = self.hub.next_auction_id()
            self.hub.auction_lots[lot_id] = AuctionLot(
                lot_id=lot_id,
                state=0,
                seller_id=self.character.character_id,
                seller_name=self.character.name,
                highest_bidder_id=0,
                highest_bidder_name="",
                min_bid=min_bid,
                current_bid=0,
                increment=max(1, min_bid // 10),
                preview_duration=preview_seconds,
                bid_duration=bid_duration,
                preview_end_at=now + preview_seconds,
                bid_end_at=now + preview_seconds + bid_duration,
                item_name=(definition.name if definition is not None else "未知物品"),
                item_count=quantity,
                item=escrow,
            )
            self.store.save()
            self.hub.persist_auctions()
        if removed:
            self._send_inventory_clear(bag_slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._broadcast_auction_snapshot()

    def _bid_auction_lot(self, lot_id: int, bid: int) -> None:
        now = int(time.time())
        previous_online: FakeFlashSession | None = None
        with self.hub.lock:
            lot = self.hub.auction_lots.get(lot_id)
            if (
                lot is None
                or lot.state != 1
                or now >= lot.bid_end_at
                or lot.seller_id == self.character.character_id
            ):
                self._send_dynamic_info("当前竞拍已结束或不能竞拍自己的物品。")
                return
            required = lot.min_bid if lot.current_bid <= 0 else lot.current_bid + lot.increment
            if bid < required:
                self._send_dynamic_info(f"出价不得低于 {required} 元宝。")
                return
            same_bidder = lot.highest_bidder_id == self.character.character_id
            debit = bid - lot.current_bid if same_bidder else bid
            if debit <= 0 or self.store.state.cash_money < debit:
                self._send_dynamic_info("元宝不足，无法完成出价。")
                return
            previous_id = lot.highest_bidder_id
            previous_bid = lot.current_bid
            with self.store.lock:
                self.store.state.cash_money -= debit
                self.store.save()
            if previous_id > 0 and not same_bidder:
                previous_store, previous_online = self._character_store_for_id(previous_id)
                if previous_store is not None:
                    with previous_store.lock:
                        previous_store.state.cash_money += previous_bid
                        previous_store.save()
            lot.highest_bidder_id = self.character.character_id
            lot.highest_bidder_name = self.character.name
            lot.current_bid = bid
            self.hub.persist_auctions()
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        if previous_online is not None:
            previous_online.send_text(
                f"{op(ServerOpcode.CASH_MONEY)}:{previous_online.store.state.cash_money}"
            )
            previous_online._send_dynamic_info("您的出价已被超过，冻结元宝已退还。")
        self._send_dynamic_info(f"加价成功，当前最高价为 {bid} 元宝。")
        self._broadcast_auction_snapshot()

    def _claim_auction_lot(self, lot_id: int) -> None:
        changed_item: InventoryItem | None = None
        created = False
        with self.hub.lock, self.store.lock:
            lot = self.hub.auction_lots.get(lot_id)
            if lot is None:
                return
            own_id = self.character.character_id
            if lot.state == 2 and lot.highest_bidder_id == own_id:
                changed_item, created = self._restore_escrow_item(self.store, lot.item)
                if changed_item is None:
                    self._send_dynamic_info("背包空间不足，无法领取竞拍物品。")
                    return
                lot.state = 4
            elif lot.state == 3 and lot.seller_id == own_id:
                changed_item, created = self._restore_escrow_item(self.store, lot.item)
                if changed_item is None:
                    self._send_dynamic_info("背包空间不足，无法取回流拍物品。")
                    return
                self.store.state.cash_money += lot.deposit
                self.hub.auction_lots.pop(lot_id, None)
            elif lot.state == 4 and lot.seller_id == own_id:
                self.store.state.cash_money += lot.current_bid + lot.deposit
                self.hub.auction_lots.pop(lot_id, None)
            else:
                self._send_dynamic_info("当前没有可领取的竞拍资产。")
                return
            self.store.save()
            self.hub.persist_auctions()
        if changed_item is not None:
            if created:
                self._send_inventory_add(changed_item, from_drop=0)
            else:
                self._send_inventory_update(changed_item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        self._broadcast_auction_snapshot()

    def _cancel_auction_lot(self, lot_id: int) -> None:
        previous_online: FakeFlashSession | None = None
        with self.hub.lock, self.store.lock:
            lot = self.hub.auction_lots.get(lot_id)
            if lot is None or lot.seller_id != self.character.character_id or lot.state not in {0, 1}:
                self._send_dynamic_info("当前竞拍不可取消。")
                return
            penalty = 2000 if lot.state == 1 else 0
            if self.store.state.cash_money < penalty:
                self._send_dynamic_info("元宝不足，无法支付竞拍违约金。")
                return
            changed_item, created = self._restore_escrow_item(self.store, lot.item)
            if changed_item is None:
                self._send_dynamic_info("背包空间不足，无法取消竞拍。")
                return
            self.store.state.cash_money += lot.deposit - penalty
            if lot.highest_bidder_id > 0:
                previous_store, previous_online = self._character_store_for_id(lot.highest_bidder_id)
                if previous_store is not None:
                    with previous_store.lock:
                        previous_store.state.cash_money += lot.current_bid
                        previous_store.save()
            self.hub.auction_lots.pop(lot_id, None)
            self.store.save()
            self.hub.persist_auctions()
        if created:
            self._send_inventory_add(changed_item, from_drop=0)
        else:
            self._send_inventory_update(changed_item, from_drop=0)
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")
        if previous_online is not None:
            previous_online.send_text(
                f"{op(ServerOpcode.CASH_MONEY)}:{previous_online.store.state.cash_money}"
            )
        self._broadcast_auction_snapshot()

    def handle_stall_action(self, read_str: str) -> None:
        """List, open, stock, rename, remove, and purchase live player stalls."""
        if self.hub is None:
            return
        fields = self._request_fields(read_str, ClientOpcode.STALL_ACTION)
        if not fields:
            return
        action = self._safe_int(fields[0], -1)
        if action in {0, 1}:
            category = self._safe_int(fields[1], 0) if action == 1 and len(fields) > 1 else -1
            keyword = fields[2].strip().casefold() if action == 1 and len(fields) > 2 else ""
            start_index = max(0, self._safe_int(fields[3 if action == 1 else 1], 0)) if len(fields) > (3 if action == 1 else 1) else 0
            end_index = max(start_index, self._safe_int(fields[4 if action == 1 else 2], start_index + 11)) if len(fields) > (4 if action == 1 else 2) else start_index + 11
            with self.hub.lock:
                matching_stalls = [
                    stall
                    for stall in self.hub.stalls.values()
                    if self._stall_matches_search(
                        stall,
                        category,
                        keyword,
                    )
                ]
            stalls = matching_stalls[start_index:end_index]
            encoded = "@".join(
                "&".join(
                    str(value)
                    for value in (
                        stall.name,
                        stall.owner_id,
                        stall.owner_name,
                        (
                            self.hub.session_for_character(stall.owner_id).character.level
                            if self.hub.session_for_character(stall.owner_id)
                            else 1
                        ),
                        sum(entry.item_type not in {op(ItemCodecType.PET), 10} for entry in stall.listings.values()),
                        sum(entry.item_type == op(ItemCodecType.PET) for entry in stall.listings.values()),
                        sum(entry.item_type == 10 for entry in stall.listings.values()),
                    )
                )
                for stall in stalls
            ) or "-"
            self.send_text(
                f"{op(ServerOpcode.STALL_ACTION)}:0:{len(matching_stalls)}:{encoded}"
            )
            return
        if action == 2 and len(fields) >= 2:
            owner_id = self._safe_int(fields[1], self.character.character_id)
            stall = self.hub.stall_for(owner_id)
            if stall is None and owner_id == self.character.character_id:
                stall = self.hub.open_stall(self)
            if stall is not None:
                self._send_stall(stall)
            else:
                self._send_dynamic_info("\u5bf9\u65b9\u5c1a\u672a\u6446\u644a")
            return
        stall = self.hub.open_stall(self)
        if action == 3 and len(fields) >= 3:
            stall.name = ":".join(fields[2:])[:30].replace(":", "：")
            self.hub.persist_stalls()
            self._send_stall(stall)
            return
        if action == 4 and len(fields) >= 6:
            bag_slot = self._safe_int(fields[2], 0)
            item = self.store.state.inventory.get(bag_slot)
            quantity = max(1, self._safe_int(fields[3], 1))
            if item is None or quantity > item.quantity:
                return
            if not self._item_can_leave_owner(item):
                self._send_dynamic_info("绑定物品不能摆摊。")
                return
            escrow_item = InventoryItem(**asdict(item))
            escrow_item.quantity = quantity
            listing = StallListing(
                uid=self.hub.next_stall_uid(),
                bag_slot=bag_slot,
                quantity=quantity,
                point_price=max(0, self._safe_int(fields[4], 0)),
                cash_price=max(0, self._safe_int(fields[5], 0)),
                item_type=(
                    self._safe_int(fields[1], op(ItemCodecType.ITEM))
                    if self._safe_int(fields[1], 0) in {
                        op(ItemCodecType.EQUIPMENT),
                        op(ItemCodecType.ITEM),
                        op(ItemCodecType.COUPLE_RING),
                    }
                    else op(ItemCodecType.ITEM)
                ),
                item=escrow_item,
            )
            with self.store.lock:
                current = self.store.state.inventory.get(bag_slot)
                if (
                    current is not item
                    or current.quantity < quantity
                    or not self._item_can_leave_owner(current)
                ):
                    return
                if current.quantity == quantity:
                    self.store.state.inventory.pop(bag_slot)
                else:
                    current.quantity -= quantity
                self.store.save()
            stall.listings[listing.uid] = listing
            self.hub.persist_stalls()
            if bag_slot not in self.store.state.inventory:
                self._send_inventory_clear(bag_slot, InventoryType.BAG)
            else:
                self._send_inventory_update(self.store.state.inventory[bag_slot], from_drop=0)
            self.send_text(self._stall_listing_payload(stall, listing, 2))
            return
        if action == 5 and len(fields) >= 4:
            pet_uid = self._safe_int(fields[1], 0)
            pet = self.store.state.pets.get(pet_uid)
            if pet is None or pet.position != op(PetPosition.BAG):
                self._send_dynamic_info("只有宠物栏中的宠物可以摆摊出售。")
                return
            if not pet.can_trade:
                self._send_dynamic_info("绑定通灵兽不能交易。")
                return
            if pet.equipment:
                self._send_dynamic_info("请先卸下通灵兽装备再上架。")
                return
            if any(entry.pet_uid == pet_uid for entry in stall.listings.values()):
                self._send_dynamic_info("这只宠物已经上架。")
                return
            listing = StallListing(
                uid=self.hub.next_stall_uid(),
                item_type=op(ItemCodecType.PET),
                pet_uid=pet_uid,
                point_price=max(0, self._safe_int(fields[2], 0)),
                cash_price=max(0, self._safe_int(fields[3], 0)),
                pet=pet,
            )
            if listing.point_price <= 0 and listing.cash_price <= 0:
                self._send_dynamic_info("出售价格不能为零。")
                return
            with self.store.lock:
                if self.store.state.pets.get(pet_uid) is not pet:
                    return
                self.store.state.pets.pop(pet_uid)
                self.store.save()
            stall.listings[listing.uid] = listing
            self.hub.persist_stalls()
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.DELETE)}:{pet_uid}"
            )
            self.send_text(self._stall_listing_payload(stall, listing, 2))
            return
        if action == 6 and len(fields) >= 2:
            uid = self._safe_int(fields[1], 0)
            listing = stall.listings.get(uid)
            if listing is not None and self._return_stall_listing(listing):
                stall.listings.pop(uid, None)
                self.hub.persist_stalls()
                self.send_text(
                    f"{op(ServerOpcode.STALL_ACTION)}:3:{stall.owner_id}:{uid}"
                )
            return
        if action == 7 and len(fields) >= 4:
            seller_id = self._safe_int(fields[1], 0)
            seller_name = fields[2]
            uid = self._safe_int(fields[3], 0)
            seller = self.hub.session_for_character(seller_id)
            if seller is None or seller.character.name != seller_name:
                seller = self.hub.session_for_name(seller_name)
            if seller is not None:
                self._buy_stall_listing(seller, uid)
            return
        if action == 8 and len(fields) >= 4:
            is_gold = bool(self._safe_int(fields[1], 0))
            gold = max(0, self._safe_int(fields[2], 0))
            cash = max(0, self._safe_int(fields[3], 0))
            if gold <= 0 or cash <= 0:
                self._send_dynamic_info("出售数量和价格必须大于零。")
                return
            available = self.store.state.money if is_gold else self.store.state.cash_money
            offered = gold if is_gold else cash
            if offered > available:
                self._send_dynamic_info("可出售的货币余额不足。")
                return
            listing = StallListing(
                uid=self.hub.next_stall_uid(),
                item_type=10,
                money_is_gold=is_gold,
                money_gold=gold,
                money_cash=cash,
            )
            with self.store.lock:
                if is_gold:
                    if self.store.state.money < offered:
                        return
                    self.store.state.money -= offered
                else:
                    if self.store.state.cash_money < offered:
                        return
                    self.store.state.cash_money -= offered
                self.store.save()
            stall.listings[listing.uid] = listing
            self.hub.persist_stalls()
            if is_gold:
                self._send_stats({StatType.MONEY: self.store.state.money})
            else:
                self.handle_cash_money("")
            self.send_text(self._stall_listing_payload(stall, listing, 2))

    def _return_stall_listing(self, listing: StallListing) -> bool:
        """Return one escrowed listing to the owner's live character state."""
        if listing.item is not None:
            item = listing.item
            if not self._has_inventory_capacity([(item.item_id, item.quantity)]):
                self._send_character_notice("背包空间不足，暂时无法下架该物品。")
                return False
            with self.store.lock:
                restored, created = self._add_inventory_item(
                    item.item_id,
                    item.quantity,
                    can_trade=item.can_trade,
                )
                if created:
                    target_slot = restored.slot
                    restored.__dict__.update(asdict(item))
                    restored.slot = target_slot
                    self.store.state.inventory[target_slot] = restored
                self.store.save()
            if created:
                self._send_inventory_add(restored, from_drop=0)
            else:
                self._send_inventory_update(restored, from_drop=0)
            return True
        if listing.pet is not None:
            if len(self.store.state.pets) >= self.store.state.pet_capacity:
                self._send_character_notice("宠物栏位不足，暂时无法下架该通灵兽。")
                return False
            pet = listing.pet
            with self.store.lock:
                unique_id = pet.unique_id
                while unique_id in self.store.state.pets:
                    unique_id += 1
                pet.unique_id = unique_id
                self.store.state.pets[unique_id] = pet
                self.store.save()
            self.send_text(
                f"{op(ServerOpcode.PET_ACTION)}:{op(PetResponseAction.CREATE)}:"
                f"{self._encode_pet_update(pet)}"
            )
            return True
        with self.store.lock:
            if listing.money_is_gold:
                self.store.state.money += listing.money_gold
            else:
                self.store.state.cash_money += listing.money_cash
            self.store.save()
        if listing.money_is_gold:
            self._send_stats({StatType.MONEY: self.store.state.money})
        else:
            self.handle_cash_money("")
        return True

    def _stall_matches_search(
        self,
        stall: StallState,
        category: int,
        keyword: str,
    ) -> bool:
        if category < 0 or not keyword:
            return True
        if category == 0:
            return keyword in stall.name.casefold()
        for listing in stall.listings.values():
            if category == 2 and listing.item_type == op(ItemCodecType.PET):
                pet = listing.pet
                if pet is not None and keyword in pet.name.casefold():
                    return True
            elif category == 1 and listing.item_type == 10:
                currency_name = "金币" if listing.money_is_gold else "元宝"
                if keyword in currency_name:
                    return True
            elif category == 1 and listing.item_type != op(ItemCodecType.PET):
                item = listing.item
                definition = (
                    GAME_DATA_CATALOG.get_item_definition(item.item_id)
                    if item is not None
                    else None
                )
                if definition is not None and keyword in definition.name.casefold():
                    return True
        return False

    def _stall_listing_payload(
        self,
        stall: StallState,
        listing: StallListing,
        mode: int,
    ) -> str:
        owner = self.hub.session_for_character(stall.owner_id) if self.hub else None
        serializer = owner or self
        listed_item = listing.item
        if listing.item_type == op(ItemCodecType.PET):
            pet = listing.pet
            encoded = serializer._encode_pet(pet).replace("&", "@") if pet is not None else "-"
        elif listing.item_type == 10:
            encoded = f"{int(listing.money_is_gold)}@{listing.money_gold}@{listing.money_cash}"
        else:
            encoded = (
                serializer._encode_item_payload(listed_item).replace("&", "@")
                if listed_item is not None
                else "-"
            )
        return (
            f"{op(ServerOpcode.STALL_ACTION)}:{mode}:{listing.uid}:{stall.owner_id}:"
            f"{listing.item_type}:{listing.point_price}:{listing.cash_price}:{encoded}"
        )

    def _original_stall_item_payload(self, owner_id: int, uid: int) -> bytes | None:
        """Resolve one authoritative listing into StallItemInfo's binary layout."""
        if self.hub is None:
            return None
        owner = self.hub.session_for_character(owner_id)
        stall = self.hub.stall_for(owner_id)
        listing = stall.listings.get(uid) if stall is not None else None
        if listing is None:
            return None
        serializer = owner or self
        if listing.item_type == op(ItemCodecType.PET):
            pet = listing.pet
            if pet is None:
                return None
            return b"".join(
                (
                    struct.pack("<3i", listing.uid, owner_id, listing.item_type),
                    self._original_utf(pet.name),
                    struct.pack("<2i", listing.point_price, listing.cash_price),
                    serializer._original_pet_payload(pet),
                )
            )
        if listing.item_type == 10:
            return b"".join(
                (
                    struct.pack("<3i", listing.uid, owner_id, listing.item_type),
                    self._original_utf("金币" if listing.money_is_gold else "元宝"),
                    struct.pack("<2i", 0, 0),
                    struct.pack(
                        "<?ii",
                        listing.money_is_gold,
                        listing.money_gold,
                        listing.money_cash,
                    ),
                )
            )
        item = listing.item
        if item is None:
            return None
        listed_item = item
        definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
        return b"".join(
            (
                struct.pack("<3i", listing.uid, owner_id, listing.item_type),
                self._original_utf(
                    definition.name if definition is not None else "未知物品"
                ),
                struct.pack("<2i", listing.point_price, listing.cash_price),
                serializer._original_item_payload(listed_item),
            )
        )

    def _send_stall(self, stall: StallState) -> None:
        owner = self.hub.session_for_character(stall.owner_id) if self.hub else None
        serializer = owner or self
        rows: list[str] = []
        for listing in stall.listings.values():
                if listing.item_type == op(ItemCodecType.PET):
                    pet = listing.pet
                    if pet is None:
                        continue
                    encoded = serializer._encode_pet(pet).replace("&", "!")
                elif listing.item_type == 10:
                    encoded = (
                        f"{int(listing.money_is_gold)}!"
                        f"{listing.money_gold}!{listing.money_cash}"
                    )
                else:
                    item = listing.item
                    if item is None:
                        continue
                    encoded = serializer._encode_item_payload(item).replace("&", "!")
                rows.append(
                    "&".join(
                        (
                            str(listing.uid),
                            str(stall.owner_id),
                            str(listing.item_type),
                            str(listing.point_price),
                            str(listing.cash_price),
                            encoded,
                        )
                    )
                )
        self.send_text(
            f"{op(ServerOpcode.STALL_ACTION)}:1:{stall.owner_id}:{stall.owner_name}:"
            f"{stall.name}:{'@'.join(rows) or '-'}:{'@'.join(stall.logs[-30:]) or '-'}"
        )

    def _buy_stall_listing(
        self,
        seller: FakeFlashSession,
        uid: int,
    ) -> bool:
        if self.hub is None:
            return False
        stall = self.hub.stall_for(seller.character.character_id)
        listing = stall.listings.get(uid) if stall else None
        if stall is None or listing is None:
            return False
        if listing.item_type == op(ItemCodecType.PET):
            return self._buy_stall_pet(seller, stall, listing)
        if listing.item_type == 10:
            return self._buy_stall_money(seller, stall, listing)
        item = listing.item
        quantity = listing.quantity
        if item is None or quantity <= 0 or not self._item_can_leave_owner(item):
            self._send_dynamic_info("绑定物品和任务物品不能出售。")
            return False
        equipment_definition = (
            GAME_DATA_CATALOG.get_equipment_definition(item.item_id)
            or GAME_DATA_CATALOG.get_pet_equipment_definition(item.item_id)
        )
        # The original purchase dialog compares StallItemInfo.point/cash directly
        # with the buyer balance and buys the complete listed stack in one request.
        point_total = listing.point_price
        cash_total = listing.cash_price
        sessions = sorted((self, seller), key=lambda value: value.character.character_id)
        with sessions[0].store.lock:
            with sessions[1].store.lock:
                if (
                    self.store.state.money < point_total
                    or self.store.state.cash_money < cash_total
                    or not self._has_inventory_capacity([(item.item_id, quantity)])
                ):
                    return False
                self.store.state.money -= point_total
                self.store.state.cash_money -= cash_total
                seller.store.state.money += point_total
                seller.store.state.cash_money += cash_total
                bought, created = self._add_inventory_item(
                    item.item_id,
                    quantity,
                    can_trade=item.can_trade,
                )
                if created:
                    target_slot = bought.slot
                    bought.__dict__.update(asdict(item))
                    bought.slot = target_slot
                    bought.quantity = quantity
                    self.store.state.inventory[target_slot] = bought
                if (
                    equipment_definition is not None
                    and equipment_definition.position == EquipmentPosition.TRANSFORM
                    and item.item_id not in self.store.state.transform_card_collection
                ):
                    self.store.state.transform_card_collection.append(item.item_id)
                    self.store.state.transform_card_collection.sort()
                if created:
                    self._send_inventory_add(bought, from_drop=1)
                else:
                    self._send_inventory_update(bought, from_drop=1)
                stall.listings.pop(uid, None)
                definition = GAME_DATA_CATALOG.get_item_definition(item.item_id)
                item_name = definition.name if definition else "未知物品"
                stall.logs.append(
                    f"{self.character.name}购买了{item_name}×{quantity}"
                )
                self.store.save()
                seller.store.save()
                self.hub.persist_stalls()
        self._send_stats(
            {
                StatType.MONEY: self.store.state.money,
            }
        )
        seller._send_stats(
            {
                StatType.MONEY: seller.store.state.money,
            }
        )
        self.handle_cash_money("")
        seller.handle_cash_money("")
        seller.send_text(
            f"{op(ServerOpcode.STALL_ACTION)}:4:{self.character.name}:"
            f"{item_name}:{point_total}:{cash_total}"
        )
        self._send_stall(stall)
        return True

    def _buy_stall_money(
        self,
        seller: FakeFlashSession,
        stall: StallState,
        listing: StallListing,
    ) -> bool:
        if listing.money_is_gold:
            if self.store.state.cash_money < listing.money_cash:
                return False
        elif self.store.state.money < listing.money_gold:
            return False
        sessions = sorted((self, seller), key=lambda value: value.character.character_id)
        with sessions[0].store.lock:
            with sessions[1].store.lock:
                if listing.money_is_gold:
                    if self.store.state.cash_money < listing.money_cash:
                        return False
                    self.store.state.money += listing.money_gold
                    self.store.state.cash_money -= listing.money_cash
                    seller.store.state.cash_money += listing.money_cash
                    item_name = f"金币×{listing.money_gold}"
                else:
                    if self.store.state.money < listing.money_gold:
                        return False
                    self.store.state.cash_money += listing.money_cash
                    self.store.state.money -= listing.money_gold
                    seller.store.state.money += listing.money_gold
                    item_name = f"元宝×{listing.money_cash}"
                stall.listings.pop(listing.uid, None)
                stall.logs.append(f"{self.character.name}购买了{item_name}")
                self.store.save()
                seller.store.save()
                self.hub.persist_stalls()
        self._refresh_stall_balances(seller)
        self._publish_stall_sale(seller, stall, listing, item_name)
        return True

    def _refresh_stall_balances(self, seller: FakeFlashSession) -> None:
        for session in (self, seller):
            session._send_stats({StatType.MONEY: session.store.state.money})
            session.handle_cash_money("")

    def _publish_stall_sale(
        self,
        seller: FakeFlashSession,
        stall: StallState,
        listing: StallListing,
        item_name: str,
    ) -> None:
        seller.send_text(
            f"{op(ServerOpcode.STALL_ACTION)}:4:{self.character.name}:"
            f"{item_name}:{listing.point_price}:{listing.cash_price}"
        )
        self._send_stall(stall)

    def handle_cash_money(self, _: str) -> None:
        """Expose the persisted premium balance used by the cash shop."""
        self.send_text(f"{op(ServerOpcode.CASH_MONEY)}:{self.store.state.cash_money}")

    def handle_cash_category(self, read_str: str) -> None:
        """回某一类的货 —— 直接来自原版抓包。"""
        fields = self._request_fields(read_str, ClientOpcode.CASH_CATEGORY)
        category_id = self._safe_int(fields[1], int(CashShopCategory.COMMON)) if len(fields) > 1 else 0
        index_begin = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
        index_end = self._safe_int(fields[3], index_begin + 19) if len(fields) > 3 else index_begin + 19
        self.active_cash_category_id = category_id
        self._send_cash_rows(
            ServerOpcode.CASH_CATEGORY,
            self._cash_rows(category_id),
            index_begin,
            index_end,
        )

    def handle_cash_search(self, read_str: str) -> None:
        """全库搜索（跨 8 类），按名字与**现价**过滤。

        客户端的搜索是跨页签的（`CashShopWindow2.__search` 先把页签切回第 0 个再发），
        所以这里搜全部；价格用抓包里的 `now_price`，与列表里显示的是同一个数。
        """
        fields = self._request_fields(read_str, ClientOpcode.CASH_SEARCH)
        keyword = fields[1].strip().lower() if len(fields) > 1 else ""
        minimum_price = max(0, self._safe_int(fields[2], 0)) if len(fields) > 2 else 0
        maximum_price = max(0, self._safe_int(fields[3], 0)) if len(fields) > 3 else 0
        index_begin = self._safe_int(fields[4], 0) if len(fields) > 4 else 0
        index_end = self._safe_int(fields[5], index_begin + 19) if len(fields) > 5 else index_begin + 19
        命中: list[dict[str, int]] = []
        for 行 in self._cash_rows():
            definition = GAME_DATA_CATALOG.get_item_definition(int(行["item_id"]))
            if definition is None:
                continue
            if keyword and keyword not in definition.name.lower():
                continue
            price = int(行["now_price"])
            if price < minimum_price or (maximum_price > 0 and price > maximum_price):
                continue
            命中.append(行)
        self._send_cash_rows(ServerOpcode.CASH_SEARCH, 命中, index_begin, index_end)

    def handle_cash_shopping(self, read_str: str) -> None:
        """买一行 —— **按 sn 成交**；报文首字段是**钱包**（0 元宝 / 1 点券），不是货架分类。"""
        fields = self._request_fields(read_str, ClientOpcode.CASH_SHOPPING)
        if len(fields) < 3:
            return
        用点券 = self._safe_int(fields[0], 0) == 1  # 三处互证：`BuyEqpWindow.as:353` `shopType = ybCheckBox.selected ? 0 : 1`、`UI.as:1453` `requestShopping(shopType, sn, quantity)`（`AllInOneProcessor.as:2789` 三个 writeInt）、自动买那段 `WaiGuaHandler.as:229/233` 1=bandMoney(点券)/0=cashMoney(元宝)。旧写法把首字段当 category_id 写进 `active_cash_category_id` ⇒ 买一次点券货把玩家的货架页顺手切走，而钱包恒按 `is_lijin` 判、那两枚勾选形同装饰。
        self._buy_cash_shop_item(
            self._safe_int(fields[1], 0),
            self._safe_int(fields[2], 0),
            用点券,
        )
        self.handle_cash_money("")
        self._send_stats({StatType.CASH_BIND: self.store.state.coupon_money})  # 礼金品(is_lijin,货架 116 行里 29 行)扣的是**点券**(coupon_money)，而 1073 只带元宝 ⇒ 不补这一发，客户端「点券」栏永不刷新（玩家报"买完点券不减少"）。同行行尾写法：本文件 126+ 处行号引用，不许增行。

    def handle_cash_item_info(self, read_str: str) -> None:
        """商品详情（1079）。

        ⚠️ 客户端只发**一个**字段，服务端把它当**物品 id** 用
        （见 `后端连接.gd::request_cash_item_info` 的注释：客户端那边 sn 与 item_id
        在本服务端下是同一个值）。原版抓包里 sn 与 item_id 是**两个不同的数**
        （sn=100 ↔ item_id=16000180），所以这里**先按 sn 找、再按 item_id 找**，
        两种调用都能对上，不会因为改了 sn 语义就把详情打断。
        """
        fields = self._request_fields(read_str, ClientOpcode.CASH_ITEM_INFO)
        编号 = self._safe_int(fields[0], 0) if fields else 0
        行 = self._cash_row_by_sn(编号)
        if 行 is None:
            for 候选 in self._cash_rows():
                if int(候选["item_id"]) == 编号:
                    行 = 候选
                    break
        if 行 is None:
            return
        definition = GAME_DATA_CATALOG.get_item_definition(int(行["item_id"]))
        if definition is None:
            return
        # 直接材料按钮那条路不会先要余额，这里补一次（与改动前一致）
        self.handle_cash_money("")
        self.send_text(
            f"{op(ServerOpcode.CASH_ITEM_INFO)}:{self._encode_cash_row(行, ':')}"
        )

    @staticmethod
    def _cash_rows(category_id: int | None = None) -> list[dict[str, int]]:
        """抓包目录里某一类（`None` = 全部）的行，且物品定义还在 GameData 里的。

        ⚠️ 那句"物品定义还在"不是可选项：抓包是 2.0.8 的，个别物品在新版 GameData 里没了，
        不过滤的话客户端会拿到一个查不到名字/图标的空壳行（原版启动器也做同样的过滤，
        `start_nya_208_isolated.py:1296-1305`）。
        """
        源 = (
            tuple(行 for 行们 in NYA208_CASH_CATALOG.values() for 行 in 行们)
            if category_id is None
            else NYA208_CASH_CATALOG.get(int(category_id), ())
        )
        行们: list[dict[str, int]] = []
        for 行 in 源:
            if GAME_DATA_CATALOG.get_item_definition(int(行["item_id"])) is None:
                continue
            改后 = cash_shop_row_override(行)
            if 改后 is not None:
                行们.append(改后)
        return 行们

    @staticmethod
    def _cash_row_by_sn(item_sn: int) -> dict[str, int] | None:
        """按 **sn** 找一行。

        ⚠️ 原版是按 `sn` 成交的，不是按 `item_id`。同一个 `item_id` 可以在同一类里
        出现两次而 sn 不同（抓包里就有：分类 7 的 sn 7017/7018 都是 `11010073`，
        但一个原价 88、一个原价 8888）。按 item_id 找会永远拿到第一行、报错价。
        """
        for 行们 in NYA208_CASH_CATALOG.values():
            for 行 in 行们:
                if int(行["sn"]) == int(item_sn):
                    return cash_shop_row_override(行)
        return None

    @classmethod
    def _cash_category_of_sn(cls, item_sn: int) -> int | None:
        for 分类, 行们 in NYA208_CASH_CATALOG.items():
            if any(int(行["sn"]) == int(item_sn) for 行 in 行们):
                return int(分类)
        return None

    @staticmethod
    def _encode_cash_row(行: dict[str, int], separator: str = "&") -> str:
        """把抓包的一行按 `CashItemInfo.as:52-70` 的字段序**原样编成文本**。

        ⚠️ 逐字段照抄抓包，**不做任何"我们自己的"加工** —— 之前那版把 16 个字段里的
        12 个写死 0，等于把原版的促销信息全丢了。客户端要的就是这 16 个数。
        原版服务端发的是**二进制**（`<ii` + 43 字节 raw），我们发**文本**：
        字段序与数值完全一致，只是编码方式不同，客户端因此一行都不用改。
        """
        fields = (
            行["sn"], 行["orig_price"], 行["now_price"], 行["is_discount"],
            行["is_time_limited"], 行["time_begin"], 行["time_end"],
            行["is_count_limited"], 行["total_count"], 行["sell_count"],
            行["is_new"], 行["is_hot"], 行["is_lijin"], 行["item_id"],
            行["expire_days"], 行["is_package"],
        )
        return separator.join(str(v) for v in fields)

    def _send_cash_rows(
        self,
        response_opcode: ServerOpcode,
        rows: list[dict[str, int]],
        index_begin: int,
        index_end: int | None = None,
    ) -> None:
        """发一页。`total` 用**过滤后的整类条数**，与原版 `send_nya208_cash_rows` 一致。"""
        起 = max(0, index_begin)
        页长 = max(0, (index_end - 起 + 1)) if index_end is not None else self.CASH_SHOP_PAGE_SIZE
        if 页长 == 0:
            页长 = self.CASH_SHOP_PAGE_SIZE
        页 = rows[起 : 起 + 页长]
        self.send_text(
            f"{op(response_opcode)}:{len(rows)}:{len(页)}:"
            f"{'@'.join(self._encode_cash_row(行) for 行 in 页) or '-'}"
        )

    def _recharge_vip_level(self) -> int:
        """Return the highest VIP level earned by the persisted recharge total."""
        recharge_total = max(0, int(self.store.state.recharge_total))
        highest = 0
        # Vip.info.config is authored as a sparse level map (1..13 in the
        # current Nya 2.1.1 data), so do not assume every integer has a row.
        for level in range(1, 100):
            authored = GAME_DATA_CATALOG.vip_config(level)
            if not authored:
                continue
            charge = self._safe_int(authored.get("charge"), -1)
            if charge < 0 or recharge_total < charge:
                continue
            highest = max(
                highest,
                self._safe_int(authored.get("vipLevel"), level),
            )
        return max(0, highest)

    def _has_active_vip_card(self, now_epoch: int | None = None) -> bool:
        """Return whether the separate timed VIP-card entitlement is active."""
        if not self.character.vip:
            return False
        expires_at = self.store.state.vip_expires_at
        return expires_at <= 0 or expires_at > (
            int(time.time()) if now_epoch is None else now_epoch
        )

    def _effective_vip_level(self, now_epoch: int | None = None) -> int:
        """Combine recharge VIP with a card, whose maximum contribution is VIP1."""
        recharge_level = self._recharge_vip_level()
        card_level = 1 if self._has_active_vip_card(now_epoch) else 0
        return max(recharge_level, card_level)

    def _has_active_vip(self, now_epoch: int | None = None) -> bool:
        """Return whether recharge or a timed VIP card grants any VIP access."""
        return self._effective_vip_level(now_epoch) > 0

    def _expire_vip_if_needed(self, now_epoch: int | None = None) -> bool:
        """Clear an expired timed entitlement while retaining its icon id for removal."""
        now = int(time.time()) if now_epoch is None else now_epoch
        if (
            not self.character.vip
            or self.store.state.vip_expires_at <= 0
            or self.store.state.vip_expires_at > now
        ):
            return False
        with self.store.lock:
            self.character.vip = False
            self.store.state.vip_expires_at = 0
            self.store.save()
        return True

    def _refresh_vip_entitlement(self) -> None:
        """Expire VIP promptly and remove the native buff icon without reconnecting."""
        if self._expire_vip_if_needed():
            self._send_vip_status(refresh_expiry=False)

    def _send_vip_status(self, *, refresh_expiry: bool = True) -> None:
        """Refresh the native VIP buff icon, expiration tooltip, and portrait badge."""
        if refresh_expiry:
            self._expire_vip_if_needed()
        card_active = self._has_active_vip_card()
        level = self._effective_vip_level()
        # Command 1 controls the separate timed VIP-card buff on the client
        # (API.dataCenter.isVIP), including free world-map transfers. Recharge
        # VIP belongs to command 2 and must not enable that card-only flag.
        card_status_level = 1 if card_active else 0
        # Keep the last card id for the native icon-removal packet after a
        # card expires; recharge-only VIP accounts use the standard fallback.
        item_id = self.store.state.vip_item_id or 15_021_000
        expires_at = self.store.state.vip_expires_at if card_active else 0
        if card_active and expires_at <= 0:
            # Legacy permanent cards keep the same native expiration display.
            expires_at = int(datetime(2099, 12, 31, 23, 59, 59).timestamp())
        status_params = {
            "itemId": item_id,
            "vipLevel": card_status_level,
            "vipExpireTime": datetime.fromtimestamp(expires_at or int(time.time())),
        }
        authored = GAME_DATA_CATALOG.vip_config(level) if level else {}
        level_params = {
            "charge": self._safe_int(authored.get("charge"), 0),
            "vipLevel": self._safe_int(authored.get("vipLevel"), level),
        }
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.VIP,
                struct.pack("<i", 1) + build_original_object_buffer(status_params),
            )
            self.send_original_packet(
                ServerOpcode.VIP,
                struct.pack("<i", 2) + build_original_object_buffer(level_params),
            )
            return
        self.send_json(
            {
                "jylx": ServerOpcode.VIP,
                "command": 1,
                "itemId": item_id,
                "vipLevel": card_status_level,
                "vipExpireTime": (expires_at or int(time.time())) * 1_000,
            }
        )
        self.send_json({"jylx": ServerOpcode.VIP, "command": 2, **level_params})

    def _send_vip_action_result(
        self,
        command: int,
        params: dict[str, Any],
    ) -> None:
        """Send one native VIP Object response used by the speed-up window."""
        if self.wire_mode == "original":
            self.send_original_packet(
                ServerOpcode.VIP,
                struct.pack("<i", command) + build_original_object_buffer(params),
            )
            return
        self.send_json(
            {
                "jylx": ServerOpcode.VIP,
                "command": command,
                **params,
            }
        )

    @staticmethod
    def _vip_pve_week_key() -> str:
        iso_year, iso_week, _ = date.today().isocalendar()
        return f"{iso_year}-W{iso_week:02d}"

    def _vip_sweep_public_results(
        self,
        rewards: Iterable[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Hide persisted claim metadata that the Flash result rows do not consume."""
        return [
            {
                "chapterName": str(reward.get("chapterName") or "精英副本"),
                "items": [
                    {
                        "itemId": self._safe_int(item.get("itemId"), 0),
                        "count": max(1, self._safe_int(item.get("count"), 1)),
                    }
                    for item in reward.get("items") or []
                    if isinstance(item, dict)
                    and GAME_DATA_CATALOG.get_item_definition(
                        self._safe_int(item.get("itemId"), 0)
                    )
                    is not None
                ][:15],
                "goldReward": max(
                    0, self._safe_int(reward.get("goldReward"), 0)
                ),
                "rewardId": self._safe_int(reward.get("rewardId"), 0),
                "copyId": self._safe_int(reward.get("copyId"), 0),
                "canClaim": bool(reward.get("canClaim", True)),
            }
            for reward in rewards
            if isinstance(reward, dict)
        ]

    def _next_vip_sweep_reward_id(self) -> int:
        existing = {
            self._safe_int(reward.get("rewardId"), 0)
            for reward in self.store.state.vip_sweep_pending
            if isinstance(reward, dict)
        }
        candidate = max(1, int(time.time() * 1_000) % 2_000_000_000)
        while candidate in existing:
            candidate = 1 if candidate >= 2_147_483_647 else candidate + 1
        return candidate

    def _roll_vip_elite_sweep_items(
        self,
        copy_id: int,
        boss_id: int,
    ) -> list[dict[str, Any]]:
        """Mirror one elite Boss kill while keeping claimable instances server-side."""
        definition = GAME_DATA_CATALOG.get_monster_definition(boss_id)
        raw_drops: list[tuple[int, int, int, bool]] = []
        previous_copy_id = self.active_hero_copy_id
        previous_boss_id = self.active_hero_boss_id
        try:
            self.active_hero_copy_id = copy_id
            self.active_hero_boss_id = boss_id
            raw_drops.extend(self._roll_restoration_monster_drops(boss_id))
        finally:
            self.active_hero_copy_id = previous_copy_id
            self.active_hero_boss_id = previous_boss_id
        for _ in range(5):
            rolled = self._roll_monster_item_drop(
                boss_id,
                definition.level,
                True,
            )
            if rolled is None:
                continue
            item_id, aptitude, count = rolled
            raw_drops.append((item_id, aptitude, count, True))

        items: list[dict[str, Any]] = []
        for item_id, aptitude, count, can_trade in raw_drops:
            if GAME_DATA_CATALOG.get_item_definition(item_id) is None:
                continue
            quantity = max(1, count)
            if GAME_DATA_CATALOG.is_equipment_item(item_id):
                for _ in range(quantity):
                    items.append(
                        {
                            "itemId": item_id,
                            "count": 1,
                            "aptitude": max(1, min(4, aptitude)),
                            "canTrade": bool(can_trade),
                        }
                    )
                    if len(items) >= 15:
                        return items
                continue
            existing = next(
                (
                    item
                    for item in items
                    if item["itemId"] == item_id
                    and item["canTrade"] == bool(can_trade)
                ),
                None,
            )
            if existing is not None:
                existing["count"] = min(9_999, existing["count"] + quantity)
            else:
                items.append(
                    {
                        "itemId": item_id,
                        "count": min(9_999, quantity),
                        "aptitude": max(1, min(5, aptitude)),
                        "canTrade": bool(can_trade),
                    }
                )
            if len(items) >= 15:
                break
        return items

    def _handle_vip_elite_sweep(self, tab_id: int) -> None:
        if not self._has_active_vip():
            self._send_system_chat("VIP 才能使用精英副本扫荡。")
            self._send_vip_action_result(3, {"results": []})
            return
        if (
            self.active_copy_id is not None
            or self.active_hero_copy_id is not None
            or self.active_pve_level
        ):
            self._send_system_chat("当前正在副本中，无法使用高手速成。")
            self._send_vip_action_result(3, {"results": []})
            return
        if self.store.state.vip_sweep_pending:
            self._send_system_chat(
                "请先领取上一批扫荡奖励；未领取奖励会在重新打开窗口后恢复。"
            )
            self._send_vip_action_result(
                3,
                {
                    "results": self._vip_sweep_public_results(
                        self.store.state.vip_sweep_pending
                    ),
                    "restored": True,
                },
            )
            return
        self._refresh_hero_day()
        config = self._hero_config()
        raw_tab = config.get(str(tab_id)) or config.get(tab_id)
        if (
            not isinstance(raw_tab, dict)
            or not self._safe_int(raw_tab.get("show"), 0)
            or self.character.level
            < max(1, self._safe_int(raw_tab.get("reqLevel"), 1))
        ):
            self._send_system_chat("该精英副本尚未开放。")
            self._send_vip_action_result(3, {"results": []})
            return
        maps = raw_tab.get("maps") if isinstance(raw_tab.get("maps"), dict) else {}
        counts = self.store.state.progression.hero_enter_counts
        next_reward_id = self._next_vip_sweep_reward_id()
        new_rewards: list[dict[str, Any]] = []
        for raw_copy_id, raw_copy in sorted(maps.items(), key=lambda entry: int(entry[0])):
            if not isinstance(raw_copy, dict):
                continue
            copy_id = self._safe_int(raw_copy_id, 0)
            boss_id = self._safe_int(raw_copy.get("boss"), 0)
            if (
                copy_id <= 0
                or boss_id <= 0
                or counts.get(copy_id, 0) >= 3
            ):
                continue
            definition = GAME_DATA_CATALOG.get_monster_definition(boss_id)
            reward = {
                "chapterName": (
                    f"{str(raw_tab.get('tabName') or raw_tab.get('name') or '精英副本')}"
                    f"·{definition.name}"
                ),
                "items": self._roll_vip_elite_sweep_items(copy_id, boss_id),
                "goldReward": max(1, definition.level * 15),
                "rewardId": next_reward_id,
                "copyId": copy_id,
                "canClaim": True,
            }
            new_rewards.append(reward)
            next_reward_id = (
                1
                if next_reward_id >= 2_147_483_647
                else next_reward_id + 1
            )
        if new_rewards:
            with self.store.lock:
                for reward in new_rewards:
                    copy_id = self._safe_int(reward.get("copyId"), 0)
                    counts[copy_id] = counts.get(copy_id, 0) + 1
                self.store.state.vip_sweep_pending.extend(new_rewards)
                self.store.save()
        self._send_vip_action_result(
            3,
            {
                "results": self._vip_sweep_public_results(
                    self.store.state.vip_sweep_pending
                )
            },
        )

    def _handle_vip_sweep_claim(self, reward_id: int, copy_id: int) -> None:
        if not self._has_active_vip():
            self._send_vip_action_result(
                4,
                {"success": False, "rewardId": reward_id},
            )
            return
        reward: dict[str, Any] | None = None
        reward_index = -1
        for index, candidate in enumerate(self.store.state.vip_sweep_pending):
            if (
                self._safe_int(candidate.get("rewardId"), 0) == reward_id
                and (
                    copy_id <= 0
                    or self._safe_int(candidate.get("copyId"), 0) == copy_id
                )
            ):
                reward = candidate
                reward_index = index
                break
        if reward is None:
            self._send_vip_action_result(
                4,
                {"success": False, "rewardId": reward_id},
            )
            return
        rewards = [
            (
                self._safe_int(item.get("itemId"), 0),
                max(1, self._safe_int(item.get("count"), 1)),
            )
            for item in reward.get("items") or []
            if isinstance(item, dict)
        ]
        if not self._has_inventory_capacity(rewards):
            self._send_system_chat("背包空间不足，无法领取扫荡奖励。")
            self._send_vip_action_result(
                4,
                {"success": False, "rewardId": reward_id},
            )
            return
        inventory_changes: list[tuple[InventoryItem, bool]] = []
        with self.store.lock:
            for raw_item in reward.get("items") or []:
                if not isinstance(raw_item, dict):
                    continue
                item_id = self._safe_int(raw_item.get("itemId"), 0)
                count = max(1, self._safe_int(raw_item.get("count"), 1))
                if GAME_DATA_CATALOG.get_item_definition(item_id) is None:
                    continue
                item, created = self._add_inventory_item(
                    item_id,
                    count,
                    can_trade=bool(raw_item.get("canTrade", True)),
                )
                if created and GAME_DATA_CATALOG.is_equipment_item(item_id):
                    item.aptitude = max(
                        1,
                        min(4, self._safe_int(raw_item.get("aptitude"), 2)),
                    )
                    # Reward rows carry no badge tail info; tail wins (报修 2026-10-28).
                    self._apply_badge_aptitude(item)
                    equipment = GAME_DATA_CATALOG.get_equipment_definition(item_id)
                    if equipment is not None and equipment.position != EquipmentPosition.TRANSFORM:
                        item.plus_attributes = self._generate_plus_attributes(
                            item,
                            equipment,
                            equipment_plus_attribute_count(item.aptitude, self.random),
                        )
                inventory_changes.append((item, created))
            self.store.state.money += max(
                0, self._safe_int(reward.get("goldReward"), 0)
            )
            self.store.state.vip_sweep_pending.pop(reward_index)
            self.store.save()
        for item, created in inventory_changes:
            if created:
                self._send_inventory_add(item, from_drop=0)
            else:
                self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self._send_vip_action_result(
            4,
            {"success": True, "rewardId": reward_id},
        )

    def _handle_vip_pve_sweep(self) -> None:
        empty = {"results": [], "sweptCount": 0, "totalYueLi": 0}
        if not self._has_active_vip():
            self._send_system_chat("VIP 才能使用百炼忍传扫荡。")
            self._send_vip_action_result(5, empty)
            return
        if self.store.state.vip_sweep_pending:
            self._send_system_chat(
                "请先领取精英副本扫荡奖励，再进行百炼忍传扫荡。"
            )
            self._send_vip_action_result(
                5,
                {
                    **empty,
                    "preserveEliteResults": True,
                },
            )
            return
        if (
            self.active_copy_id is not None
            or self.active_hero_copy_id is not None
            or self.active_pve_level
        ):
            self._send_system_chat("当前正在副本中，无法使用高手速成。")
            self._send_vip_action_result(5, empty)
            return
        week_key = self._vip_pve_week_key()
        state = self.store.state
        if state.vip_pve_sweep_week_key == week_key:
            self._send_vip_action_result(5, empty)
            return
        levels = GAME_DATA_CATALOG.pve_levels()
        maximum = min(
            max(0, state.progression.pve_progress),
            len(levels),
        )
        results: list[dict[str, Any]] = []
        total_yueli = 0
        for level_number in range(1, maximum + 1):
            level = levels.get(level_number)
            battle = level.get("A") if isinstance(level, dict) else None
            if not isinstance(battle, dict):
                continue
            yueli = max(0, self._safe_int(battle.get("point"), 0))
            total_yueli += yueli
            results.append(
                {
                    "level": level_number,
                    "name": str(
                        level.get("name") or level.get("title") or "百炼忍传"
                    ),
                    "yueLi": yueli,
                }
            )
        if not results:
            self._send_vip_action_result(5, empty)
            return
        with self.store.lock:
            state.progression.pve_points += total_yueli
            state.vip_pve_sweep_week_key = week_key
            self.store.save()
        self._send_vip_action_result(
            5,
            {
                "results": results,
                "sweptCount": len(results),
                "totalYueLi": total_yueli,
            },
        )

    def handle_vip(self, read_str: str) -> None:
        """Serve portable VIP services and the native speed-up window."""
        fields = self._request_fields(read_str, ClientOpcode.VIP)
        action = self._safe_int(fields[0], 0) if fields else 0
        # 随身药店/仓库的 `_has_active_vip()` 拒绝分支 2026-10-25 按用户要求删掉
        # （用户：「vip 完全删掉，远程仓库/药店直接开放给所有玩家」）。
        # ⚠ 这一份是**运行时真正加载的夹具**（`服务端/runtime/tools/`），
        #   `2.2.3/tools/` 那一份 §3.273 已经改过；两份必须一致，别只改一边。
        # 动作 5/6 是原版的元宝那条（2 元宝/次）：本工程客户端已不再发，
        # 服务端留着兼容别的客户端，不判 VIP。
        if action in {1, 3, 5}:
            if action == 5 and not self._charge_portable_service(2):
                return
            self._send_npc_shop(14)
            return
        if action in {2, 4, 6}:
            if action == 6 and not self._charge_portable_service(2):
                return
            self._send_storage_open()
            return
        if action == 7:
            tab_id = self._safe_int(fields[1], -1) if len(fields) > 1 else -1
            self._handle_vip_elite_sweep(tab_id)
            return
        if action == 8:
            reward_id = self._safe_int(fields[1], 0) if len(fields) > 1 else 0
            copy_id = self._safe_int(fields[2], 0) if len(fields) > 2 else 0
            self._handle_vip_sweep_claim(reward_id, copy_id)
            return
        if action == 9:
            results = (
                self._vip_sweep_public_results(
                    self.store.state.vip_sweep_pending
                )
                if self._has_active_vip()
                else []
            )
            self._send_vip_action_result(
                3,
                {
                    "results": results,
                    "restored": True,
                },
            )
            return
        if action == 10:
            self._handle_vip_pve_sweep()
            return
        self._send_vip_status()

    def _merchant_shop_layout(
        self,
        npc_template_id: int,
    ) -> tuple[tuple[str, str, tuple[int, ...], int], ...] | None:
        layout = self.MERCHANT_SHOP_LAYOUT.get(npc_template_id)
        if layout is not None:
            return layout
        _, role = GAME_DATA_CATALOG.npc_functions.get(npc_template_id, ("", ""))
        layout_template_id = self.MERCHANT_ROLE_LAYOUT_TEMPLATE_IDS.get(role)
        return self.MERCHANT_SHOP_LAYOUT.get(layout_template_id)

    def _merchant_shop_id(self, npc_template_id: int) -> int:
        if npc_template_id in self.MERCHANT_SHOP_LAYOUT or npc_template_id in NYA208_MERCHANT_CATALOG:
            return npc_template_id
        _, role = GAME_DATA_CATALOG.npc_functions.get(npc_template_id, ("", ""))
        return self.MERCHANT_ROLE_LAYOUT_TEMPLATE_IDS.get(role, npc_template_id)

    def _merchant_shop_config(self, npc_template_id: int) -> dict[str, Any]:
        """Return the live editor inventory and pricing for the NPC's merchant role."""
        shop_id = self._merchant_shop_id(npc_template_id)
        captured_shop = NYA208_MERCHANT_CATALOG.get(npc_template_id)
        captured_prices: dict[str, int] = {}
        if captured_shop is not None:
            tabs = []
            for captured_tab in captured_shop.get("tabs", ()):
                items = [
                    dict(item)
                    for item in captured_tab.get("items", ())
                    if isinstance(item, dict)
                ]
                tabs.append(
                    {
                        "name": str(captured_tab.get("name") or "商品"),
                        "enabled": True,
                        "itemIds": [int(item["item_id"]) for item in items],
                        "items": items,
                    }
                )
                captured_prices.update(
                    {str(item["item_id"]): int(item["price"]) for item in items}
                )
        else:
            layout = self._merchant_shop_layout(npc_template_id)
            if layout is None:
                layout = (("消耗品", "XiaoHao", (), 24), ("技能书", "JiNengShu", (), 24))
            tabs: list[dict[str, Any]] = []
            for tab_name, section_name, category_prefixes, maximum_rows in layout:
                item_ids = GAME_DATA_CATALOG.merchant_item_ids(
                    section_name,
                    category_prefixes,
                    maximum_rows,
                )
                if npc_template_id == 14 and section_name == "XiaoHao":
                    # The medicine NPC is not the general-goods NPC. Pet food is
                    # an authored consumable, but it must stay on the grocery shelf.
                    item_ids = tuple(
                        item_id
                        for item_id in item_ids
                        if (
                            definition := GAME_DATA_CATALOG.get_item_definition(item_id)
                        ) is not None
                        and (definition.hp_restore > 0 or definition.mp_restore > 0)
                    )
                tabs.append({"name": tab_name, "enabled": True, "itemIds": list(item_ids[:maximum_rows])})

        override = editor_shop_override("npc_shops", shop_id)
        if isinstance(override.get("tabs"), list):
            tabs = [tab for tab in override["tabs"] if isinstance(tab, dict)]
        if override.get("enabled") is False:
            tabs = []
        prices = captured_prices
        if isinstance(override.get("itemPrices"), dict):
            prices.update(override["itemPrices"])
        try:
            buy_multiplier = max(0.0, float(override.get("buyPriceMultiplier", 1.0)))
            sell_multiplier = max(0.0, float(override.get("sellPriceMultiplier", 0.5)))
        except (TypeError, ValueError):
            buy_multiplier, sell_multiplier = 1.0, 0.5
        return {
            "shop_id": shop_id,
            "tabs": tabs,
            "prices": prices,
            "buy_multiplier": buy_multiplier,
            "sell_multiplier": sell_multiplier,
        }

    def _send_legacy_npc_shop(self, npc_template_id: int | None = None) -> None:
        """Open the role-appropriate inventory, including live editor prices."""
        resolved_npc_id = npc_template_id or self.QUEST_NPC_TEMPLATE_ID
        encoded_tabs: list[str] = []
        config = self._merchant_shop_config(resolved_npc_id)
        for tab in config["tabs"]:
            if tab.get("enabled") is False:
                continue
            tab_name = str(tab.get("name") or "商品")
            item_ids = tab.get("itemIds") if isinstance(tab.get("itemIds"), list) else []
            encoded_items: list[str] = []
            for raw_item_id in item_ids:
                item_id = self._safe_int(raw_item_id, 0)
                definition = GAME_DATA_CATALOG.get_item_definition(item_id)
                if definition is None:
                    continue
                price = self._merchant_price(item_id, config)
                item_type = (
                    ItemCodecType.EQUIPMENT
                    if GAME_DATA_CATALOG.is_equipment_item(item_id)
                    else ItemCodecType.ITEM
                )
                encoded_items.append(
                    f"{item_id}#{price}#0#{price}#{_item_stack_limit(item_id)}#"
                    f"{op(item_type)}#false"
                )
            if encoded_items:
                encoded_tabs.append(f"{tab_name}&{'!'.join(encoded_items)}")
        self.send_text(
            f"{op(ServerOpcode.OPEN_NPC_SHOP)}:"
            f"{resolved_npc_id}:"
            f"{'@'.join(encoded_tabs)}"
        )
        if resolved_npc_id in self.NEW_PLAYER_MERCHANT_IDS:
            self._queue_tutorial_once(
                f"npc-shop:{resolved_npc_id}",
                BeginUiEffect.NPC_SHOP,
            )

    def _send_npc_shop(self, npc_template_id: int | None = None) -> None:
        """Open a merchant with exact captured row metadata when available."""
        resolved_npc_id = npc_template_id or self.QUEST_NPC_TEMPLATE_ID
        config = self._merchant_shop_config(resolved_npc_id)
        encoded_tabs: list[str] = []
        for tab in config["tabs"]:
            if tab.get("enabled") is False:
                continue
            tab_name = str(tab.get("name") or "商品").translate(SIMPLIFIED_TRANSLATION)
            item_ids = tab.get("itemIds") if isinstance(tab.get("itemIds"), list) else []
            encoded_items: list[str] = []
            for raw_item_id in item_ids:
                item_id = self._safe_int(raw_item_id, 0)
                definition = GAME_DATA_CATALOG.get_item_definition(item_id)
                if definition is None:
                    continue
                captured = self._captured_merchant_item(config, item_id)
                price = self._merchant_price(item_id, config)
                item_type = int(captured["item_type"]) if captured is not None else op(
                    ItemCodecType.EQUIPMENT
                    if GAME_DATA_CATALOG.is_equipment_item(item_id)
                    else ItemCodecType.ITEM
                )
                slot_max = (
                    max(1, int(captured["slot_max"]))
                    if captured is not None
                    else _item_stack_limit(item_id)
                )
                can_recharge = bool(captured.get("can_recharge", False)) if captured else False
                encoded_items.append(
                    f"{item_id}#{price}#0#{price}#{slot_max}#"
                    f"{item_type}#{str(can_recharge).lower()}"
                )
            if encoded_items:
                encoded_tabs.append(f"{tab_name}&{'!'.join(encoded_items)}")
        self.send_text(
            f"{op(ServerOpcode.OPEN_NPC_SHOP)}:{resolved_npc_id}:"
            f"{'@'.join(encoded_tabs)}"
        )
        if resolved_npc_id in self.NEW_PLAYER_MERCHANT_IDS:
            self._queue_tutorial_once(
                f"npc-shop:{resolved_npc_id}",
                BeginUiEffect.NPC_SHOP,
            )

    def _mystery_shop_catalog(self) -> list[int]:
        """Return unique, currently enabled cash items that the client can render."""
        # ⚠️ 2026-09-26 改：来源从"重建的分类目录"换成**原版抓包**
        return list(dict.fromkeys(int(行["item_id"]) for 行 in self._cash_rows()))

    def _refresh_mystery_shop(self, *, manual: bool = False) -> bool:
        """Rotate five bound products and persist the six-hour refresh deadline."""
        progression = self.store.state.progression
        now = int(time.time())
        catalog = self._mystery_shop_catalog()
        if len(catalog) < 5:
            self._send_system_chat("神秘商店当前没有足够的有效商品。")
            return False
        if manual:
            with self.store.lock:
                if self.store.state.cash_money < 50:
                    self._send_system_chat("元宝不足，手动刷新神秘商店需要50元宝。")
                    return False
                self.store.state.cash_money -= 50
        seed = (
            self.character.character_id * 1_000_003
            + now
            + progression.mystery_shop_refresh_at * 31
        )
        selected = random.Random(seed).sample(catalog, 5)
        with self.store.lock:
            progression.mystery_shop_item_ids = selected
            progression.mystery_shop_bought_ids = []
            progression.mystery_shop_refresh_at = now + 6 * 60 * 60
            self.store.save()
        if manual:
            self.handle_cash_money("")
        return True

    def _ensure_mystery_shop(self) -> bool:
        progression = self.store.state.progression
        valid = (
            len(progression.mystery_shop_item_ids) == 5
            and all(
                GAME_DATA_CATALOG.get_item_definition(item_id) is not None
                for item_id in progression.mystery_shop_item_ids
            )
        )
        if not valid or progression.mystery_shop_refresh_at <= int(time.time()):
            return self._refresh_mystery_shop()
        return True

    def _mystery_shop_row(self, item_id: int) -> tuple[int, int]:
        # ⚠️ 按 item_id 找抓包里的行（神秘商店的存档存的是 item_id，不是 sn）
        行 = next((r for r in self._cash_rows() if int(r["item_id"]) == int(item_id)), None)
        price = max(1, int(行["now_price"])) if 行 is not None else 1
        index = self.store.state.progression.mystery_shop_item_ids.index(item_id)
        # The original window explicitly supports both point-coupon and ingot rows.
        return price, 1 if index % 2 else 0

    def _send_mystery_shop(self) -> None:
        if not self._ensure_mystery_shop():
            return
        progression = self.store.state.progression
        remain_seconds = max(
            0, progression.mystery_shop_refresh_at - int(time.time())
        )
        bought = set(progression.mystery_shop_bought_ids)
        rows: list[tuple[int, int, int, int, int, int]] = []
        for item_id in progression.mystery_shop_item_ids:
            price, money_type = self._mystery_shop_row(item_id)
            rows.append(
                (
                    item_id,
                    1,
                    price,
                    money_type,
                    price,
                    int(item_id in bought),
                )
            )

        if self.wire_mode != "original":
            encoded_rows = "@".join(
                "&".join(str(value) for value in row) for row in rows
            ) or "-"
            self.send_text(
                f"{op(ServerOpcode.OPEN_SECRET_SHOP)}:{remain_seconds}:"
                f"{encoded_rows}:100"
            )
            return

        body = bytearray(struct.pack("<ii", remain_seconds, len(rows)))
        for row in rows:
            body.extend(
                struct.pack(
                    "<6i",
                    *row,
                )
            )
        body.extend(struct.pack("<i", 100))
        self.send_original_packet(ServerOpcode.OPEN_SECRET_SHOP, bytes(body))

    def _buy_mystery_shop_item(self, item_id: int) -> None:
        progression = self.store.state.progression
        if not self._ensure_mystery_shop():
            return
        if (
            item_id not in progression.mystery_shop_item_ids
            or item_id in progression.mystery_shop_bought_ids
        ):
            self._send_mystery_shop()
            return
        price, money_type = self._mystery_shop_row(item_id)
        if self._complete_cash_shop_purchase(
            item_id,
            1,
            price,
            use_bound_cash=money_type == 1,
            force_bound=True,
        ):
            with self.store.lock:
                progression.mystery_shop_bought_ids.append(item_id)
                self.store.save()
            if money_type == 1:
                self._send_stats({StatType.CASH_BIND: self.store.state.coupon_money})
            else:
                self.handle_cash_money("")
        self._send_mystery_shop()

    def handle_npc_shop(self, read_str: str) -> None:
        """Buy or sell local items with persisted character gold."""
        fields = self._request_fields(read_str, ClientOpcode.NPC_SHOP)
        if not fields:
            return
        special_action = self._safe_int(fields[0], -1)
        if special_action == 6:
            if self.character.level < 25:
                self._send_system_chat("达到25级后才能开启神秘商店。")
                return
            self._send_mystery_shop()
            return
        if special_action == 7 and len(fields) >= 2:
            self._buy_mystery_shop_item(self._safe_int(fields[1], 0))
            return
        if special_action == 8:
            if self.character.level < 25:
                self._send_system_chat("达到25级后才能开启神秘商店。")
                return
            if self._refresh_mystery_shop(manual=True):
                self._send_mystery_shop()
            return
        try:
            action = ShopAction(self._safe_int(fields[0], -1))
        except ValueError:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        if action == ShopAction.BUY and len(fields) >= 3:
            self._buy_shop_item(self._safe_int(fields[1], 0), self._safe_int(fields[2], 0))
        elif action == ShopAction.SELL and len(fields) >= 4:
            self._sell_shop_item(
                self._safe_int(fields[1], 0),
                self._safe_int(fields[2], 0),
                self._safe_int(fields[3], 0),
            )
        elif action == ShopAction.SELL_ALL_NORMAL_EQUIPMENT and len(fields) >= 3:
            self._sell_matching_equipment(
                maximum_aptitude=self._safe_int(fields[1], 0),
                maximum_strength=self._safe_int(fields[2], 0),
            )
        elif action == ShopAction.ONE_KEY_SELL_EQUIPMENT and len(fields) >= 5:
            self._sell_matching_equipment(
                maximum_required_level=self._safe_int(fields[1], 0),
                maximum_strength=self._safe_int(fields[2], 0),
                maximum_aptitude=self._safe_int(fields[3], 0),
                sell_targets=self._safe_int(fields[4], 1),  # `PacketCreator.as:102-111` = writeByte(5)+4 个 writeInt；第四个是 `QuickSaleWindow.as:18-22` 的 1装备|2残卷|4玉链 位图
            )
        else:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)

    def _send_shop_confirmation(self, code: ShopConfirmCode) -> None:
        """Finish one original shop transaction in both Flash transports."""
        self.send_text(f"{op(ServerOpcode.CONFIRM_SHOP_TRANSACTION)}:{op(code)}")

    def _buy_shop_item(self, item_id: int, quantity: int) -> None:
        """Validate the active merchant row, deduct gold, and add purchased instances."""
        if quantity <= 0:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        if definition is None:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        requested_quantity = quantity
        quantity = min(quantity, _item_stack_limit(item_id))
        active_npc = self.npcs.get(self.active_npc_object_id or -1)
        config = self._merchant_shop_config(active_npc.template_id if active_npc is not None else 0)
        sold_item_ids = {
            self._safe_int(raw_id, 0)
            for tab in config["tabs"]
            if tab.get("enabled") is not False
            for raw_id in (tab.get("itemIds") or [])
        }
        if item_id not in sold_item_ids:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        total_price = self._merchant_price(item_id, config) * quantity
        with self.store.lock:
            if self.store.state.money < total_price:
                self._send_shop_confirmation(ShopConfirmCode.NO_ENOUGH_MONEY)
                self._send_system_chat("金币不足。")
                return
            if not self._has_inventory_capacity([(item_id, quantity)]):
                self._send_system_chat("背包已满。")
                return
            item, created = self._add_inventory_item(item_id, quantity)
            self.store.state.money -= total_price
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self._send_shop_confirmation(ShopConfirmCode.BUY_SUCCESS)
        if quantity != requested_quantity:
            self._send_system_chat(
                f"输入数量超过{definition.name}的堆叠上限，已按{quantity}件购买。"
            )
        self._refresh_all_original_quests()

    def _complete_cash_shop_purchase(
        self,
        item_id: int,
        quantity: int,
        unit_price: int,
        use_bound_cash: bool = False,
        force_bound: bool = False,
    ) -> bool:
        """Apply the shared persisted inventory and premium-currency transaction."""
        if quantity <= 0:
            return False
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        if definition is None:
            return False
        requested_quantity = quantity
        quantity = min(quantity, _item_stack_limit(item_id))
        total_price = max(1, unit_price) * quantity
        with self.store.lock:
            balance = (
                self.store.state.coupon_money
                if use_bound_cash
                else self.store.state.cash_money
            )
            if balance < total_price:
                self._send_system_chat("点券不足。" if use_bound_cash else "元宝不足。")
                return False
            if not self._has_inventory_capacity([(item_id, quantity)]):
                self._send_system_chat("背包已满。")
                return False
            item, created = self._add_inventory_item(
                item_id,
                quantity,
                can_trade=False if force_bound else None,
            )
            if use_bound_cash:
                self.store.state.coupon_money -= total_price
            else:
                self.store.state.cash_money -= total_price
            self.store.save()
        if created:
            self._send_inventory_add(item, from_drop=0)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_system_chat(f"购买成功，获得{definition.name}×{quantity}。")
        if quantity != requested_quantity:
            self._send_system_chat(
                f"输入数量超过堆叠上限，本次仅结算{quantity}件，未多扣货币。"
            )
        self._refresh_all_original_quests()
        return True

    def _buy_cash_shop_item(self, item_sn: int, quantity: int, 用点券: bool | None = None) -> None:
        """按 **sn** 买一行；**钱包由报文首字段定**，`isLiJin` 只是客户端的默认勾选。

        `BuyEqpWindow.as:353` `shopType = ybCheckBox.selected ? 0 : 1` → `UI.as:1453`
        `requestShopping(shopType, sn, quantity)`：1 = `bandMoney`（点券 / `coupon_money`）、
        0 = `cashMoney`（元宝）。`WaiGuaHandler.as:227` 那句 `isLiJin` 是**自动买**替玩家预选的
        默认值，不是服务端权限 —— 故只有 `用点券` 为 `None`（不带选择器的旧调用）才回落到它。
        """
        行 = self._cash_row_by_sn(item_sn)
        if 行 is None:
            return
        self._complete_cash_shop_purchase(
            int(行["item_id"]),
            quantity,
            max(1, int(行["now_price"])),
            use_bound_cash=bool(行["is_lijin"]) if 用点券 is None else 用点券,
        )

    def _sell_shop_item(self, slot: int, item_id: int, quantity: int) -> None:
        """Remove a bag quantity and pay the active merchant's configured sell rate."""
        definition = GAME_DATA_CATALOG.get_item_definition(item_id)
        if definition is None or quantity <= 0:
            self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
            return
        active_npc = self.npcs.get(self.active_npc_object_id or -1)
        config = self._merchant_shop_config(active_npc.template_id if active_npc is not None else 0)
        with self.store.lock:
            item = self.store.state.inventory.get(slot)
            if item is None or slot <= 0 or item.item_id != item_id:
                self._send_shop_confirmation(ShopConfirmCode.SHOP_ERROR)
                return
            sold = min(quantity, item.quantity)
            item.quantity -= sold
            base_price = max(1, self._safe_int(config["prices"].get(str(item_id), definition.price), definition.price))
            self.store.state.money += max(1, round(base_price * config["sell_multiplier"])) * sold
            removed = item.quantity == 0
            if removed:
                del self.store.state.inventory[slot]
            self.store.save()
        if removed:
            self._send_inventory_clear(slot, InventoryType.BAG)
        else:
            self._send_inventory_update(item, from_drop=0)
        self._send_stats({StatType.MONEY: self.store.state.money})
        self._send_shop_confirmation(ShopConfirmCode.SELL_SUCCESS)
        self._refresh_all_original_quests()

    @staticmethod
    def _original_cash_item_payload(raw_fields: list[str]) -> bytes:
        """Encode CashItemInfo.decode field order from the shared text row."""
        values = [FakeFlashSession._safe_int(value, 0) for value in raw_fields[:16]]
        values.extend([0] * (16 - len(values)))
        body = bytearray()
        body.extend(struct.pack("<iii", values[0], values[1], values[2]))
        body.extend(struct.pack("<BB", values[3] & 0xFF, values[4] & 0xFF))
        body.extend(struct.pack("<ii", values[5], values[6]))
        body.extend(struct.pack("<Bii", values[7] & 0xFF, values[8], values[9]))
        body.extend(struct.pack("<BBB", values[10] & 0xFF, values[11] & 0xFF, values[12] & 0xFF))
        body.extend(struct.pack("<iiB", values[13], values[14], values[15] & 0xFF))
        return bytes(body)
