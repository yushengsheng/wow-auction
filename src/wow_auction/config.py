"""User configuration, auction rules and their wire representation."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from functools import cached_property
import hashlib
import json
from pathlib import Path
import re

from wow_auction.game_health import DEFAULT_AUCTION_TIMEOUT_MINUTES, MAX_AUCTION_TIMEOUT_MINUTES
from wow_auction.mailbox_service import MAX_QUANTITY as MAX_PICKUP_QUANTITY
from wow_auction.storage.atomic_file import write_atomic
from wow_auction.validation import ValidationError, integer

MAX_COPPER = 100_000_000
AUCTION_DURATIONS = (2, 8, 24)
MAX_BUY_STAGES = 10
MAX_AUTO_MAIL_MONEY_INTERVAL_MINUTES = 1440

# The scalar rule fields, their UI labels and accepted ranges change together.
_RULE_INTEGERS = {
    "itemId": ("物品 ID", 1, 10_000_000),
    "buyMax": ("买入最高单价", 0, MAX_COPPER),
    "buyBatch": ("每次买入数量", 0, 10_000),
    "buyCap": ("累计买入上限", 1, 10_000),
    "sellMin": ("卖出最低单价", 0, MAX_COPPER),
    "sellFallback": ("无单兜底价", 0, MAX_COPPER),
    "sellBatch": ("每次卖出数量", 0, 10_000),
    "maxListed": ("在售数量上限", 0, 10_000),
    "minSellers": ("最低卖家人数", 0, 100_000_000),
    "minQuantity": ("最低市场数量", 0, 100_000_000),
    "strategyThreshold": ("前方库存阈值", 0, 100_000_000),
}
_RULE_REQUIRED = _RULE_INTEGERS.keys() - {"minSellers", "minQuantity", "strategyThreshold"}


def restart_time_parts(value):
    match = re.fullmatch(r"([0-9]{1,2}):([0-9]{1,2})", value.strip()) if isinstance(value, str) else None
    if match is None or int(match[1]) > 23 or int(match[2]) > 59:
        raise ValidationError("每日重启时间须为00:00至23:59")
    return int(match[1]), int(match[2])


def copper_text(value: int) -> str:
    value = integer(value, "铜币", 0, 10**15)
    gold, rest = divmod(value, 10000)
    silver, copper = divmod(rest, 100)
    return f"{gold}金{silver}银{copper}铜"


def money_to_copper(gold, silver, copper) -> int:
    total = (integer(gold, "金币", 0, MAX_COPPER // 10000) * 10000
             + integer(silver, "银币", 0, 99) * 100
             + integer(copper, "铜币", 0, 99))
    return integer(total, "总价", 0, MAX_COPPER)


def auction_duration(value) -> int:
    hours = integer(value, "上架时长", 2, 24)
    if hours not in AUCTION_DURATIONS:
        raise ValidationError("上架时长只能为2、8或24小时")
    return hours


@dataclass(frozen=True)
class BuyStage:
    buyMax: int
    buyBatch: int
    buyCap: int

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or set(value) != {"buyMax", "buyBatch", "buyCap"}:
            raise ValidationError("每个买入条件须包含最高价、买入上限和单批数量")
        return cls(integer(value["buyMax"], "阶段最高买入价", 0, MAX_COPPER),
                   integer(value["buyBatch"], "阶段单批买入数量", 0, 10_000),
                   integer(value["buyCap"], "阶段买入上限", 1, 10_000))


@dataclass(frozen=True)
class BuyStageProgress:
    stage: BuyStage
    index: int
    count: int
    bought: int
    total_cap: int
    complete: bool

    @property
    def remaining(self):
        return max(0, self.stage.buyCap - self.bought)


@dataclass(frozen=True)
class Rule:
    itemId: int
    buyMax: int = 0
    buyBatch: int = 1
    buyCap: int = 1
    sellMin: int = 0
    sellFallback: int = 0
    sellBatch: int = 0
    maxListed: int = 0
    enabled: bool = True
    buyEnabled: bool = True
    sellEnabled: bool = True
    sellMode: str = "floor"
    minSellers: int = 2
    minQuantity: int = 50
    filterEnabled: bool = True
    costCopper: int | None = None
    feeBps: int = 500
    strategyEnabled: bool = False
    strategyThreshold: int = 100
    sellDuration: int = 24
    # Existing scalar fields own stage one; only subsequent stages are stored here.
    buyStages: tuple[BuyStage, ...] = ()

    @property
    def buy_stages(self):
        return (BuyStage(self.buyMax, self.buyBatch, self.buyCap), *self.buyStages)

    def buy_progress(self, total_bought):
        total_bought = integer(total_bought, "本轮已买数量", 0, 10**15)
        stages = self.buy_stages
        total_cap = sum(stage.buyCap for stage in stages)
        remaining = total_bought
        for index, stage in enumerate(stages, 1):
            if remaining < stage.buyCap:
                return BuyStageProgress(stage, index, len(stages), remaining, total_cap, False)
            remaining -= stage.buyCap
        return BuyStageProgress(stages[-1], len(stages), len(stages), stages[-1].buyCap, total_cap, True)

    @classmethod
    def parse(cls, value: dict) -> "Rule":
        if not isinstance(value, dict) or not _RULE_REQUIRED <= value.keys() <= _RULE_ALLOWED:
            raise ValidationError("物品规则字段不完整或不受支持")
        normalized = {key: integer(value.get(key, getattr(cls, key, None)), *spec)
                      for key, spec in _RULE_INTEGERS.items()}
        defaults = {"enabled": True, "buyEnabled": bool(normalized["buyMax"] and normalized["buyBatch"]),
                    "sellEnabled": bool(normalized["sellBatch"]), "filterEnabled": True, "strategyEnabled": False}
        for key, default in defaults.items():
            flag = value.get(key, default)
            if type(flag) is not bool:
                raise ValidationError(f"{key}必须是勾选开关")
            normalized[key] = flag
        mode = value.get("sellMode", "floor")
        if mode not in ("market", "floor"):
            raise ValidationError("卖出模式必须是市价或指定底价")
        normalized["sellMode"] = mode
        normalized["sellDuration"] = auction_duration(value.get("sellDuration", 24))
        stages = value.get("buyStages", ())
        if not isinstance(stages, (list, tuple)) or len(stages) >= MAX_BUY_STAGES:
            raise ValidationError(f"每个物品最多 {MAX_BUY_STAGES} 个买入条件")
        normalized["buyStages"] = tuple(BuyStage.parse(stage) for stage in stages)
        cost = value.get("costCopper")
        normalized["costCopper"] = None if cost is None else integer(cost, "手工单位成本", 0, MAX_COPPER)
        normalized["feeBps"] = integer(value.get("feeBps", 500), "估计手续费比例", 0, 10000)
        if normalized["sellEnabled"] and normalized["sellBatch"] and not normalized["maxListed"]:
            raise ValidationError("启用卖出时，在售上限必须大于 0")
        if normalized["sellEnabled"] and normalized["sellBatch"] and mode == "floor" and 0 < normalized["sellFallback"] < normalized["sellMin"]:
            raise ValidationError("无单兜底价不能低于卖出最低价")
        return cls(**normalized)

    def to_dict(self):
        value = {key: getattr(self, key) for key in _RULE_SCALARS}
        if self.buyStages:
            value["buyStages"] = tuple(asdict(stage) for stage in self.buyStages)
        return value

    def wire(self) -> str:
        values = [self.itemId, self.buyMax, self.buyBatch, self.buyCap, self.sellMin,
                  self.sellFallback, self.sellBatch, self.maxListed, 0, 0,
                  int(self.enabled), int(self.buyEnabled), int(self.sellEnabled),
                  int(self.sellMode == "floor"), self.minSellers, self.minQuantity, int(self.filterEnabled),
                  int(self.strategyEnabled), 0]
        duration = auction_duration(self.sellDuration)
        if duration != 2 or self.buyStages:
            values.append(duration)
        if self.buyStages:
            if len(self.buyStages) >= MAX_BUY_STAGES:
                raise ValidationError(f"每个物品最多 {MAX_BUY_STAGES} 个买入条件")
            values.append(len(self.buyStages))
            for stage in self.buyStages:
                if not isinstance(stage, BuyStage):
                    raise ValidationError("买入条件格式无效")
                stage = BuyStage.parse(vars(stage))
                values.extend((stage.buyMax, stage.buyBatch, stage.buyCap))
        return ",".join(map(str, values))


_RULE_SCALARS = tuple(f.name for f in fields(Rule) if f.name != "buyStages")
_RULE_ALLOWED = set(_RULE_SCALARS) | {"buyStages", "cancelBelow", "cancelUndercut"}


def trade_signature(config):
    """Retain compatibility with diagnostic callers supplying configuration-like objects."""
    if isinstance(config, Config):
        return config.trade_signature
    return _trade_signature(config)


def _trade_signature(config):
    value = ["WAA_TRADE_2", config.budget, config.rule_wires]
    item_range = (getattr(config, "item_interval_min", 1), getattr(config, "item_interval_max", 3))
    if item_range != (1, 3):
        value.extend(item_range)
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Config:
    interval: int = field(default=150, compare=False)
    budget: int = 19
    jump_interval: int = 150
    game_exe: str = ""
    rules: tuple[Rule, ...] = (
        Rule(3372, sellMin=46, sellFallback=100, sellBatch=5, maxListed=5),
        Rule(3371, buyMax=19, buyBatch=1, buyCap=1),
    )
    interval_max: int | None = field(default=None, compare=False)
    jump_interval_max: int | None = None
    auto_reentry: bool = False
    daily_restart: bool = False
    daily_restart_time: str = "22:00"
    item_interval_min: int = 1
    item_interval_max: int = 3
    auto_pickup: bool = False
    pickup_quantity: int = 20
    auction_timeout_minutes: int = DEFAULT_AUCTION_TIMEOUT_MINUTES
    auto_mail_money: bool = False
    mail_money_interval_minutes: int = 60

    def __post_init__(self):
        if self.interval_max is None:
            object.__setattr__(self, "interval_max", 210 if self.interval == 150 else self.interval)
        if self.jump_interval_max is None:
            object.__setattr__(self, "jump_interval_max", 210 if self.jump_interval == 150 else self.jump_interval)

    @cached_property
    def rule_wires(self) -> tuple[str, ...]:
        """Encode once per immutable configuration. Sending CONFIG validates a fresh copy."""
        return tuple(rule.wire() for rule in self.rules)

    @cached_property
    def trade_signature(self) -> str:
        return _trade_signature(self)

    @classmethod
    def parse(cls, value: dict) -> "Config":
        if not isinstance(value, dict):
            raise ValidationError("配置必须是 JSON 对象")
        if set(value) - {"interval", "interval_max", "budget", "jump_interval", "jump_interval_max", "game_exe",
                         "rules", "auto_reentry", "daily_restart", "daily_restart_time", "item_interval_min",
                         "item_interval_max", "auto_pickup", "pickup_quantity", "hang_minutes",
                         "auction_timeout_minutes", "auto_mail_money", "mail_money_interval_minutes"}:
            raise ValidationError("配置含不支持的字段")
        rules = value["rules"] if "rules" in value else [r.to_dict() for r in cls().rules]
        if not isinstance(rules, list):
            raise ValidationError("物品规则必须为列表")
        parsed = tuple(Rule.parse(r) for r in rules)
        if len({r.itemId for r in parsed}) != len(parsed):
            raise ValidationError("物品 ID 不能重复")
        interval = integer(value.get("interval", 150), "查价间隔", 30, 86400)
        interval_max = integer(value.get("interval_max", interval if "interval" in value else 210), "查价最大间隔", interval, 86400)
        item_min = integer(value.get("item_interval_min", 1), "逐物品最短间隔", 1, 86400)
        item_max = integer(value.get("item_interval_max", 3), "逐物品最长间隔", item_min, 86400)
        jump_interval = integer(value.get("jump_interval", interval), "轻微移动间隔", 0, 86400)
        if jump_interval == 0:
            default_jump_max = 0
        elif "jump_interval" in value:
            default_jump_max = jump_interval
        elif "interval" in value:
            default_jump_max = interval_max
        else:
            default_jump_max = 210
        jump_max = integer(value.get("jump_interval_max", default_jump_max),
                           "轻微移动最大间隔", jump_interval, 86400)
        if 0 < jump_interval < 30:
            raise ValidationError("轻微移动间隔至少 30 秒，0 为关闭")
        if jump_interval == 0 and jump_max != 0:
            raise ValidationError("关闭轻微移动时，最小和最大间隔都必须为 0")
        game_exe = value.get("game_exe", "")
        auto_reentry = value.get("auto_reentry", False)
        if type(auto_reentry) is not bool:
            raise ValidationError("自动返回拍卖行须为勾选开关")
        # Older saves included the previous three-minute default even when
        # it was never edited. Carry forward only non-default custom values.
        timeout = integer(value.get("auction_timeout_minutes", value.get("hang_minutes", cls.auction_timeout_minutes)),
                          "拍卖行超时时间（分钟）", 1, MAX_AUCTION_TIMEOUT_MINUTES)
        if "auction_timeout_minutes" not in value and timeout == 3:
            timeout = cls.auction_timeout_minutes
        daily_restart = value.get("daily_restart", False)
        if type(daily_restart) is not bool:
            raise ValidationError("每日重启须为勾选开关")
        auto_pickup = value.get("auto_pickup", cls.auto_pickup)
        if type(auto_pickup) is not bool:
            raise ValidationError("自动取件须为勾选开关")
        pickup_quantity = integer(value.get("pickup_quantity", cls.pickup_quantity),
                                  "每次取件数量", 1, MAX_PICKUP_QUANTITY)
        auto_mail_money = value.get("auto_mail_money", cls.auto_mail_money)
        if type(auto_mail_money) is not bool:
            raise ValidationError("定时收金币须为勾选开关")
        mail_money_interval = integer(value.get("mail_money_interval_minutes", cls.mail_money_interval_minutes),
                                      "自动收金币间隔", 1, MAX_AUTO_MAIL_MONEY_INTERVAL_MINUTES)
        hour, minute = restart_time_parts(value.get("daily_restart_time", "22:00"))
        if not isinstance(game_exe, str) or len(game_exe) > 32768:
            raise ValidationError("游戏路径无效")
        result = cls(interval,
                   integer(value.get("budget", 19), "全程买入预算", 0, MAX_COPPER),
                   jump_interval, game_exe, parsed, interval_max, jump_max, auto_reentry, daily_restart,
                   f"{hour:02d}:{minute:02d}", item_min, item_max, auto_pickup, pickup_quantity, timeout,
                   auto_mail_money, mail_money_interval)
        return result

    def to_dict(self) -> dict:
        return {"budget": self.budget,
                "jump_interval": self.jump_interval, "game_exe": self.game_exe,
                "rules": [rule.to_dict() for rule in self.rules],
                "jump_interval_max": self.jump_interval_max, "auto_reentry": self.auto_reentry,
                "auction_timeout_minutes": self.auction_timeout_minutes,
                "daily_restart": self.daily_restart, "daily_restart_time": self.daily_restart_time,
                "item_interval_min": self.item_interval_min, "item_interval_max": self.item_interval_max,
                "auto_pickup": self.auto_pickup, "pickup_quantity": self.pickup_quantity,
                "auto_mail_money": self.auto_mail_money,
                "mail_money_interval_minutes": self.mail_money_interval_minutes}


def load_config(path: Path) -> Config:
    if not path.exists():
        return Config(rules=(), budget=0)
    try:
        return Config.parse(json.loads(path.read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise ValidationError("读取配置失败；原配置已保留") from None


def save_config(path: Path, config: Config):
    payload = json.dumps(Config.parse(config.to_dict()).to_dict(), ensure_ascii=False, indent=2)
    try:
        write_atomic(path, (payload + "\n").encode("utf-8"))
    except OSError:
        raise ValidationError("配置保存失败，原配置未被替换") from None
