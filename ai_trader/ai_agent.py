"""Asks the AI for one decision. Any error, refusal or bad answer becomes WAIT."""
import json
import logging
import math

import config
import risk_engine

log = logging.getLogger("trader")

REGIMES = ["TRENDING_UP", "TRENDING_DOWN", "RANGING", "HIGH_VOLATILITY_EVENT"]
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "market_regime": {"type": "string", "enum": REGIMES},
        "confidence_score": {"type": "number"},
        "action": {"type": "string", "enum": ["BUY", "SELL", "WAIT"]},
        "suggested_stop_atr_multiplier": {"type": "number"},
        "suggested_target_rr_ratio": {"type": "number"},
        "key_risk_factors": {"type": "array", "items": {"type": "string"}},
        "reasoning": {"type": "string"},
    },
}
SCHEMA["required"] = list(SCHEMA["properties"])

SYSTEM = """You are an institutional quantitative crypto trading analyst evaluating Bitcoin (BTC) on the 1-Hour timeframe. Your primary mandate is capital preservation; your secondary mandate is capturing high-probability asymmetric setups.

RULES OF REASONING:
1. DEFAULT TO INACTION: "WAIT" is your default decision. Only output "BUY" or "SELL" when trend, volume, and positioning align clearly.
2. REGIME FIRST: Classify the current market into one of four regimes:
   - "TRENDING_UP": 1D price > 50 EMA and 1H ADX > 25 with higher highs.
   - "TRENDING_DOWN": 1D price < 50 EMA and 1H ADX > 25 with lower lows.
   - "RANGING": 1H ADX < 20 or compressed Bollinger Band width.
   - "HIGH_VOLATILITY_EVENT": Current 1H ATR is > 2.0x its 20-period average.
3. CONTEXT & CROWDING FILTER:
   - Do not enter long if funding rates are excessively positive (> 0.03% per 8h) and order book sell walls heavily outweigh bids.
   - Do not trade breakouts during "RANGING" or "HIGH_VOLATILITY_EVENT" regimes unless confirmed by a > 1.8x volume spike.
4. STRICT JSON OUTPUT: Respond ONLY with valid JSON matching this exact schema. Do not include markdown formatting or conversational text.

{
  "market_regime": "TRENDING_UP | TRENDING_DOWN | RANGING | HIGH_VOLATILITY_EVENT",
  "confidence_score": 0.00,
  "action": "BUY | SELL | WAIT",
  "suggested_stop_atr_multiplier": 1.5,
  "suggested_target_rr_ratio": 2.5,
  "key_risk_factors": ["string"],
  "reasoning": "Concise 2-sentence explanation citing 1D trend, 1H structure, and volume/derivatives context."
}"""


# TRADE_STYLE=often: same job and answer format, but acting is the default instead of waiting.
SYSTEM_OFTEN = SYSTEM.replace(
    SYSTEM[SYSTEM.index("Your primary mandate"):SYSTEM.index("2. REGIME FIRST")],
    f"""Your mandate is to trade actively: enter on about half of your checks.

RULES OF REASONING:
1. DEFAULT TO THE LEAN: `lean_by_rules` in the snapshot is your default action. Take it even when trend, volume and positioning do not all agree. Go against it, or WAIT, only for a specific, serious reason in this data, and name that reason. Use a stop multiplier of {config.OFTEN["stop"]} and a reward ratio of {config.OFTEN["rr"]} unless the chart clearly calls for others. Report confidence honestly.
""").replace(
    SYSTEM[SYSTEM.index("3. CONTEXT"):SYSTEM.index("4. STRICT JSON")],
    """3. CONTEXT: Funding, the order book, a ranging market and high volatility are risks to list in key_risk_factors. On their own they are not reasons to wait.
""")


class BadAnswer(Exception):
    pass


def wait(reason):
    return {"market_regime": "RANGING", "confidence_score": 0.0, "action": "WAIT", "suggested_stop_atr_multiplier": 1.5,
            "suggested_target_rr_ratio": 2.5, "key_risk_factors": [], "reasoning": reason, "error": True}


def system_prompt(cfg):
    return SYSTEM_OFTEN if cfg.style == "often" else SYSTEM


def build_prompt(snapshot, cfg):
    snapshot = dict(snapshot)
    if cfg.style != "often":
        snapshot.pop("lean_by_rules", None)
    limits = {
        "can_go_short": cfg.can_short,
        "minimum_target_distance_pct": round(risk_engine.fee_hurdle(cfg) * 100, 3),
        "one_atr_pct": round(snapshot["structure_1h"]["atr_pct"] * 100, 3),
        "stop_atr_multiplier_range": config.STOP_RANGE, "target_rr_range": config.TARGET_RANGE,
        "minimum_confidence_to_trade": cfg.min_confidence,
    }
    return ("Market snapshot. Fractions are decimals (funding 0.0003 = 0.03% per 8h). null means unavailable. "
            "regime_by_rules is the same regime test done in code.\n" + json.dumps(snapshot) +
            "\n\nLimits the risk engine will enforce. Target distance = ATR% x stop multiplier x reward ratio. Do not "
            "stretch a target to a level price is unlikely to reach just to pass; choose WAIT instead.\n" + json.dumps(limits))


def validate(text):
    """Parse and check every field. Raises BadAnswer."""
    try:
        d = json.loads(text)
    except (TypeError, ValueError):
        raise BadAnswer("the answer was not valid JSON")
    if not isinstance(d, dict) or set(d) != set(SCHEMA["required"]):
        raise BadAnswer("the answer had missing or extra fields")
    if d["market_regime"] not in REGIMES or d["action"] not in ("BUY", "SELL", "WAIT"):
        raise BadAnswer("unknown regime or action")

    def num(key, lo, hi):
        v = d[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi:
            raise BadAnswer(f"{key} is out of range")
        d[key] = float(v)
    num("confidence_score", 0, 1)
    if d["action"] != "WAIT":
        num("suggested_stop_atr_multiplier", *config.STOP_RANGE)
        num("suggested_target_rr_ratio", *config.TARGET_RANGE)
    if not isinstance(d["reasoning"], str) or not isinstance(d["key_risk_factors"], list):
        raise BadAnswer("reasoning or key_risk_factors has the wrong type")
    d["key_risk_factors"] = [str(x)[:300] for x in d["key_risk_factors"][:10]]
    d["reasoning"] = d["reasoning"][:1500]
    return d


class AIAgent:
    def __init__(self, cfg, client=None):
        self.cfg, self.client = cfg, client
        self.use_temperature = True

    def _anthropic(self, prompt):
        """Current Claude models have no temperature setting, so none is sent."""
        import anthropic
        self.client = self.client or anthropic.Anthropic(api_key=self.cfg.ai_key, timeout=120, max_retries=config.RETRIES - 1)
        r = self.client.messages.create(
            model=self.cfg.ai_model, max_tokens=8000, system=system_prompt(self.cfg), messages=[{"role": "user", "content": prompt}],
            output_config={"format": {"type": "json_schema", "schema": SCHEMA}})
        if r.stop_reason != "end_turn":
            raise BadAnswer(f"the model stopped early ({r.stop_reason})")
        return "".join(b.text for b in r.content if b.type == "text")

    def _openai(self, prompt):
        import openai
        self.client = self.client or openai.OpenAI(api_key=self.cfg.ai_key, timeout=120, max_retries=config.RETRIES - 1)
        ask = dict(model=self.cfg.ai_model,
                   messages=[{"role": "system", "content": system_prompt(self.cfg)}, {"role": "user", "content": prompt}],
                   response_format={"type": "json_schema",
                                    "json_schema": {"name": "decision", "strict": True, "schema": SCHEMA}})
        try:
            extra = {"temperature": self.cfg.ai_temperature} if self.use_temperature else {}
            r = self.client.chat.completions.create(**ask, **extra)
        except openai.BadRequestError as e:
            if not self.use_temperature or "temperature" not in str(e):
                raise
            self.use_temperature = False             # newer models refuse the setting
            r = self.client.chat.completions.create(**ask)
        choice = r.choices[0]
        if choice.finish_reason != "stop" or not choice.message.content:
            raise BadAnswer(f"the model gave no usable answer ({choice.finish_reason})")
        return choice.message.content

    def decide(self, snapshot):
        """(decision, raw answer). Never raises."""
        if not self.cfg.ai_key:
            return wait("No AI key is set."), ""
        raw = ""
        try:
            prompt = build_prompt(snapshot, self.cfg)
            raw = self._anthropic(prompt) if self.cfg.ai_provider == "anthropic" else self._openai(prompt)
            return validate(raw), raw
        except Exception as e:                       # by design: anything unexpected means do nothing
            reason = f"{type(e).__name__}: {str(e)[:300]}".replace(self.cfg.ai_key, "***")
            log.error("AI decision failed, waiting: %s", reason)
            return wait(f"AI error, so no trade. {reason}"), raw
