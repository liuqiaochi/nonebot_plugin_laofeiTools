"""
NovelAI 画图模块 — 调用 NovelAI 文生图 API

触发方式：ai画图 <提示词>   （别名：ai生图 / ai绘画 / ai绘图）
提示词支持用竖线 `|` 分隔负面提示词，例如：ai画图 1girl, cat ears | bad hands, blurry
权限：仅群聊可用，需超级管理员开启
"""

import asyncio
import base64
import json
import io
import os
import random
import re
import tempfile
import zipfile

import httpx
from nonebot import on_command, get_driver
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageEvent,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.log import logger
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.permission import SUPERUSER

from ..config import (
    is_novelai_group_enabled,
    enable_novelai_group,
    disable_novelai_group,
    get_novelai_model,
    set_novelai_model,
    DATA_DIR,
)
from .data_utils import safe_json_save
from .help_image import render_help_image

# ========== 配置 ==========

NOVELAI_ENDPOINT = "https://image.novelai.net/ai/generate-image"
# 账户 / 额度查询端点（注意：同为 image.novelai.net，api.novelai.net 已废弃）
NOVELAI_ACCOUNT_ENDPOINT = "https://image.novelai.net/user/subscription"

# tier 数字 -> 订阅档位名称（/user/subscription 仅返回 tier 数字）
_TIER_NAMES = {0: "Paper", 1: "Tablet", 2: "Scroll", 3: "Opus"}
# Opus 免费 V5 世代满额估算张数（标准 V5 正常分辨率 832×1216、28 步下的经验值，用于把剩余百分比折算为张数）
_FREE_V5_FULL_IMAGES = 1730

# 浏览器 UA，规避 NovelAI 反爬拦截（Cloudflare 403）
_NOVELAI_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# 全局单任务锁：NovelAI 同账号仅允许一个生成任务，避免并发请求导致失败
ai_draw_lock = asyncio.Lock()

# 默认生成参数
DEFAULT_MODEL = "nai-diffusion-4-5-curated"
DEFAULT_WIDTH = 832
DEFAULT_HEIGHT = 1216
DEFAULT_STEPS = 28
DEFAULT_SCALE = 5.0
DEFAULT_SAMPLER = "k_euler_ancestral"
DEFAULT_NOISE_SCHEDULE = "karras"

# 模型别名 -> 原始模型名
NOVELAI_MODEL_ALIASES = {
    "v4.5": "nai-diffusion-4-5-curated",
    "v4.5-full": "nai-diffusion-4-5",
    "v4": "nai-diffusion-4-curated-preview",
    "v4-full": "nai-diffusion-4-full",
    "v5": "nai-diffusion-5-full",
    "v5-full": "nai-diffusion-5-full",
    "v5-curated": "nai-diffusion-5-curated",
    "v3": "nai-diffusion-3",
    "v2": "nai-diffusion-2",
    "furry": "nai-diffusion-furry-3",
}
_VALID_MODELS = set(NOVELAI_MODEL_ALIASES.values())

# 默认负面提示词（质量过滤）
DEFAULT_NEGATIVE = (
    "nsfw, lowres, bad anatomy, bad hands, text, error, missing fingers, "
    "extra digit, fewer digits, cropped, worst quality, low quality, "
    "normal quality, jpeg artifacts, signature, watermark, username, blurry"
)

# ========== 用户级画图设置（仿 everpic 的 user_settings 机制） ==========

# 用户设置文件（落 data/laofei_tools/，符合项目数据约定）
NOVELAI_USER_SETTINGS_FILE = DATA_DIR / "novelai_user_settings.json"

# NAI 支持的采样器
NAI_SAMPLERS = {
    "k_euler", "k_euler_ancestral", "k_euler_sqrt", "k_euler_sqrt_ancestral",
    "k_heun", "k_heun_ancestral",
    "k_dpmpp_2m", "k_dpmpp_2m_sde", "k_dpmpp_2m_sde_gpu", "k_dpmpp_2m_alt",
    "k_dpmpp_2m_ancestral", "k_dpmpp_2s", "k_dpmpp_2s_ancestral",
    "k_dpmpp_3m_sde", "k_dpmpp_3m_sde_gpu",
    "k_dpm_2m", "k_dpm_2m_alt", "k_llama",
    "ddpm", "ddim_v3", "uni_pc", "uni_pc_bh2",
}

# UC 预设：字符串 -> v4_negative_prompt.uc_preset 整数值（参考 NovelAI SDK 映射）
# human_focus=3 即用户要的「uc present: human focus」
NAI_UC_PRESETS = {
    "strong": 0,
    "light": 1,
    "furry_focus": 2,
    "human_focus": 3,
    "none": 4,
}

# 用户可设置字段的默认值
DEFAULT_NAI_SETTINGS = {
    "steps": DEFAULT_STEPS,                       # 28
    "scale": DEFAULT_SCALE,                       # 5.0
    "sampler": DEFAULT_SAMPLER,                   # k_euler_ancestral
    "quality_toggle": True,                       # quality tags: standard 开启
    "uc_preset": "light",                         # 默认 light
    "cfg_rescale": 0.0,                           # prompt guidance rescale
}

# 字段校验规则
NAI_SETTING_FIELDS = {
    "steps":         {"type": int,   "min": 1,   "max": 50,  "label": "Steps"},
    "scale":         {"type": float, "min": 0.0, "max": 30.0, "label": "Prompt Guidance (CFG)"},
    "sampler":       {"type": "enum", "choices": NAI_SAMPLERS, "label": "Sampler"},
    "quality_toggle": {"type": bool, "label": "Quality Tags"},
    "uc_preset":     {"type": "enum", "choices": set(NAI_UC_PRESETS.keys()), "label": "UC Preset"},
    "cfg_rescale":   {"type": float, "min": 0.0, "max": 1.0,  "label": "Prompt Guidance Rescale"},
}

# 中文别名 -> 字段名
NAI_SETTING_ALIASES = {
    "步数": "steps", "step": "steps",
    "引导": "scale", "guidance": "scale", "cfg": "scale", "promptguidance": "scale",
    "采样器": "sampler", "sampler": "sampler",
    "质量": "quality_toggle", "quality": "quality_toggle", "质量标签": "quality_toggle",
    "uc": "uc_preset", "预设": "uc_preset", "ucpreset": "uc_preset",
    "重缩放": "cfg_rescale", "rescale": "cfg_rescale", "重标度": "cfg_rescale",
}


def _resolve_nai_field(name: str) -> str | None:
    name = (name or "").lower().strip()
    if name in NAI_SETTING_FIELDS:
        return name
    return NAI_SETTING_ALIASES.get(name)


def _load_user_settings() -> dict:
    if NOVELAI_USER_SETTINGS_FILE.exists():
        try:
            with open(NOVELAI_USER_SETTINGS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def _save_user_settings(data: dict):
    safe_json_save(NOVELAI_USER_SETTINGS_FILE, data)


def get_nai_draw_settings(user_id: str) -> dict:
    """获取用户画图设置，缺失字段用默认值补全"""
    data = _load_user_settings()
    return {**DEFAULT_NAI_SETTINGS, **data.get(str(user_id), {})}


def update_nai_draw_setting(user_id: str, key: str, value) -> dict:
    """更新单个设置项，返回更新后的完整设置"""
    data = _load_user_settings()
    uid = str(user_id)
    if uid not in data:
        data[uid] = {}
    data[uid][key] = value
    _save_user_settings(data)
    return {**DEFAULT_NAI_SETTINGS, **data[uid]}


def reset_nai_draw_settings(user_id: str):
    """重置用户设置为默认"""
    data = _load_user_settings()
    data.pop(str(user_id), None)
    _save_user_settings(data)


driver = get_driver()


@driver.on_startup
async def _check_novelai_key():
    """bot 启动时检查 NovelAI API Key 是否已配置"""
    api_key = getattr(driver.config, "novelai_api_key", "")
    if not api_key:
        logger.error("=" * 50)
        logger.error("❌ NovelAI API Key 未配置！novelai 画图功能将不可用。")
        logger.error("请在 .env 文件中添加：NOVELAI_API_KEY=pst-xxxx")
        logger.error("=" * 50)
    else:
        logger.info("NovelAI API Key 已配置（模型默认: "
                    f"{getattr(driver.config, 'novelai_model', DEFAULT_MODEL)}）")


def _get_api_key() -> str:
    return getattr(get_driver().config, "novelai_api_key", "") or ""


def _get_model(group_id: str) -> str:
    """解析本群当前模型（群级设置优先，否则 config 默认）"""
    raw = get_novelai_model(group_id)
    if raw:
        return raw
    return getattr(get_driver().config, "novelai_model", "") or DEFAULT_MODEL


def _resolve_model(key: str):
    """将用户输入的别名/原始名解析为原始模型名，无法识别返回 None"""
    key = (key or "").strip().lower()
    if key in NOVELAI_MODEL_ALIASES:
        return NOVELAI_MODEL_ALIASES[key]
    if key in _VALID_MODELS:
        return key
    return None


def _is_v4_model(model: str) -> bool:
    """v4 / v4.5 / v5 系列使用 v4_prompt 结构，其余（v3/v2/furry）使用旧 prompt/uc 结构"""
    return model.startswith("nai-diffusion-4") or model.startswith("nai-diffusion-5")


# ========== 尺寸参数 ==========

# NovelAI 自定义尺寸约束：宽高须为 64 的倍数，单边范围 64~1600
_NAI_SIZE_UNIT = 64
_NAI_SIZE_MIN = 64
_NAI_SIZE_MAX = 1600

# 尺寸预设：关键字 -> (宽, 高)，均为 64 的倍数，适配 NovelAI v4/v5 潜在空间
SIZE_PRESETS = {
    "竖": (832, 1216), "竖图": (832, 1216), "竖屏": (832, 1216), "portrait": (832, 1216),
    "横": (1216, 832), "横图": (1216, 832), "横屏": (1216, 832), "landscape": (1216, 832),
    "方": (1024, 1024), "方图": (1024, 1024), "正方形": (1024, 1024), "square": (1024, 1024),
}


def _fix_nai_side(v: int) -> int:
    """把单边长度规整到 NovelAI 合法值：先四舍五入到最近的 64 倍数，
    再夹紧到 [64, 1600]。用户随手写的非 64 倍数尺寸会在此被自动修正。"""
    v = int(v / _NAI_SIZE_UNIT + 0.5) * _NAI_SIZE_UNIT
    return max(_NAI_SIZE_MIN, min(_NAI_SIZE_MAX, v))


def _clamp_to_nai(w: int, h: int):
    """把宽高规整为 NovelAI 合法尺寸（均为 64 倍数、单边 64~1600）。"""
    return _fix_nai_side(w), _fix_nai_side(h)


def _ratio_to_pixels(a: int, b: int):
    """把比例 a:b 换算为最接近、且单边均 ≤1600 的 64 倍数像素尺寸。"""
    w = a * _NAI_SIZE_UNIT
    h = b * _NAI_SIZE_UNIT
    mx = max(w, h)
    if mx > _NAI_SIZE_MAX:
        scale = _NAI_SIZE_MAX / mx
        w = int(w * scale / _NAI_SIZE_UNIT + 0.5) * _NAI_SIZE_UNIT
        h = int(h * scale / _NAI_SIZE_UNIT + 0.5) * _NAI_SIZE_UNIT
    return _clamp_to_nai(w, h)


# ai画图 指令用法说明（空参数时复用）
AI_DRAW_USAGE = (
    "用法：ai画图 [尺寸] <提示词>\n"
    "尺寸（可选，放在最前）：\n"
    "  预设：竖 / 横 / 方\n"
    "  绝对尺寸：WxH（如 576x1024、1280X576），非 64 倍数会自动取整\n"
    "  比例：a:b（如 9:16、16:9、20:9），自动换算为 64 倍数像素\n"
    "  单边范围 64~1600，超出会自动夹紧\n"
    "  不写尺寸默认竖屏 832×1216\n"
    "示例：\n"
    "  ai画图 1girl, cat ears, masterpiece\n"
    "  ai画图 576x1024 1girl\n"
    "  ai画图 9:16 1girl        # 竖屏手机比例\n"
    "  ai画图 9:20 1girl        # 竖屏超长（20:9 手机），20:9 则是横向超宽\n"
    "  ai画图 横 风景, 日落\n"
    "  ai画图 方 一只猫\n"
    "支持用 | 分隔负面提示词：ai画图 1girl | bad hands, blurry"
)


def _resolve_size_arg(token: str):
    """解析指令首 token 作为尺寸参数。

    支持三种写法：
      1. 预设名：竖 / 横 / 方（及英文别名 portrait / landscape / square 等）
      2. 绝对尺寸：WxH，如 576x1024 / 1280X576（非 64 倍数自动取整，超 1600 夹紧）
      3. 比例：a:b，如 9:16 / 16:9 / 20:9（自动换算为 64 倍数像素）

    返回：
      - None         : 不是尺寸参数（整句应作为提示词）
      - (w, h) tuple : 已解析 / 规整后的尺寸（宽, 高）
    """
    if not token:
        return None
    t = token.strip().lower()

    # 1) 预设名
    if t in SIZE_PRESETS:
        return SIZE_PRESETS[t]

    # 2) 绝对尺寸 WxH（支持 x / X / * / × 分隔）
    m = re.match(r"^(\d+)[xX*×](\d+)$", t)
    if m:
        return _clamp_to_nai(int(m.group(1)), int(m.group(2)))

    # 3) 比例 a:b
    m = re.match(r"^(\d+):(\d+)$", t)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if a > 0 and b > 0:
            return _ratio_to_pixels(a, b)

    return None


def _build_payload(prompt: str, negative: str, model: str, width: int = DEFAULT_WIDTH, height: int = DEFAULT_HEIGHT, settings: dict | None = None) -> dict:
    """构造 NovelAI 文生图请求体（按模型版本自动切换 payload 结构）

    settings: 用户级画图设置（来自 get_nai_draw_settings），缺失字段用默认值补全
    """
    # 合并默认值，保证 settings 缺字段时也能正常生成
    s = {**DEFAULT_NAI_SETTINGS, **(settings or {})}

    # 自动追加质量标签（避免重复）
    base_caption = prompt.strip()
    low = base_caption.lower()
    if "masterpiece" not in low:
        base_caption = f"{base_caption}, very aesthetic, masterpiece, no text"

    neg_caption = negative.strip() if negative.strip() else DEFAULT_NEGATIVE

    params = {
        "characterPrompts": [],
        "width": width,
        "height": height,
        "steps": s["steps"],
        "scale": s["scale"],
        "sampler": s["sampler"],
        "noise_schedule": DEFAULT_NOISE_SCHEDULE,
        "seed": random.randint(0, 2**31 - 1),
        "n_samples": 1,
        "qualityToggle": s["quality_toggle"],
        "cfg_rescale": s["cfg_rescale"],
    }

    if _is_v4_model(model):
        # v4 / v4.5：结构化 v4_prompt
        params["params_version"] = 3
        params["v4_prompt"] = {
            "caption": {
                "base_caption": base_caption,
                "char_captions": [],
            },
            "use_coords": False,
            "use_order": True,
        }
        params["v4_negative_prompt"] = {
            "caption": {
                "base_caption": neg_caption,
                "char_captions": [],
            },
            "legacy_uc": False,
            # UC 预设（人类聚焦等）：字符串 -> 整数值；未知值回退 light(1)
            "uc_preset": NAI_UC_PRESETS.get(s["uc_preset"], 1),
        }
    else:
        # v3 / v2 / furry：旧式 prompt / uc
        params["params_version"] = 1
        params["prompt"] = base_caption
        params["uc"] = neg_caption

    return {
        "action": "generate",
        "input": base_caption,
        "model": model,
        "parameters": params,
    }


def _extract_image(resp: httpx.Response) -> bytes:
    """从响应中提取 PNG 字节（兼容直接图片 / ZIP 包两种返回形式）"""
    content_type = resp.headers.get("content-type", "")
    content = resp.content

    # 直接返回图片
    if content_type.startswith("image/"):
        return content

    # JSON 错误响应
    if content_type.startswith("application/json"):
        try:
            err = resp.json()
            msg = err.get("message") or err.get("error") or str(err)
        except Exception:
            msg = content[:300].decode(errors="replace")
        raise RuntimeError(f"NovelAI 返回错误：{msg}")

    # 尝试作为 ZIP 解析（多图/单图均可能被打包）
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            pngs = [n for n in zf.namelist() if n.lower().endswith(".png")]
            if not pngs:
                raise RuntimeError("NovelAI 返回包中未找到 PNG 图片")
            return zf.read(pngs[0])
    except zipfile.BadZipFile:
        # 非 ZIP 也非图片类型，按原始内容返回（兜底）
        if content[:4] == b"\x89PNG":
            return content
        raise RuntimeError(f"无法解析 NovelAI 响应（content-type={content_type}）")


# ========== 指令注册 ==========

novelai_cmd = on_command(
    "ai画图",
    aliases={"ai生图", "ai绘画", "ai绘图"},
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_cmd.handle()
async def handle_novelai(matcher: Matcher, bot: Bot, event: MessageEvent, args: Message = CommandArg()):
    """处理 novelai 画图指令（仅群聊可用，需超管开启）"""
    # 仅群聊可用
    if isinstance(event, PrivateMessageEvent):
        await matcher.finish(
            Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text("⚠️ ai画图 仅支持在群聊中使用"),
            ])
        )

    group_id = str(event.group_id)
    if not is_novelai_group_enabled(group_id):
        await matcher.finish()

    raw = args.extract_plain_text().strip()
    if not raw:
        await matcher.finish(
            Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text(AI_DRAW_USAGE),
            ])
        )

    # 解析可选尺寸参数（指令最前面的一个 token）；不写尺寸则默认竖屏
    parts = raw.split(None, 1)
    size = None
    if parts:
        r = _resolve_size_arg(parts[0])
        if r is not None:
            size = r

    if size is not None:
        prompt_part = parts[1] if len(parts) > 1 else ""
    else:
        prompt_part = raw

    if not prompt_part.strip():
        await matcher.finish(
            Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text(AI_DRAW_USAGE),
            ])
        )

    # 解析正面 / 负面提示词
    if "|" in prompt_part:
        positive, negative = prompt_part.split("|", 1)
    else:
        positive, negative = prompt_part, ""

    api_key = _get_api_key()
    if not api_key:
        await matcher.finish(
            Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text("⚠️ NovelAI API Key 未配置，请联系管理员在 .env 中设置 NOVELAI_API_KEY"),
            ])
        )

    # === 并发互斥：当前已有 ai画图 任务在进行，直接提示等待 ===
    if ai_draw_lock.locked():
        await matcher.finish(
            Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text("⚠️ 当前有 ai画图 任务正在进行，请等待其完成后再试～"),
            ])
        )

    async with ai_draw_lock:
        w = size[0] if size else DEFAULT_WIDTH
        h = size[1] if size else DEFAULT_HEIGHT
        await matcher.send(Message([MessageSegment.text(f"🎨 正在调用 NovelAI 生成图片（{w}×{h}），请稍候…")]))

        payload = _build_payload(positive, negative, _get_model(group_id), w, h, get_nai_draw_settings(str(event.user_id)))
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(NOVELAI_ENDPOINT, json=payload, headers=headers)
        except httpx.HTTPError as e:
            logger.error(f"NovelAI 请求失败：{e}")
            await matcher.finish(
                Message([
                    MessageSegment.reply(event.message_id),
                    MessageSegment.text(f"❌ 请求 NovelAI 失败：{e}"),
                ])
            )
            return

        if resp.status_code != 200:
            # 尝试以 JSON 读取错误信息
            try:
                err = resp.json()
                msg = err.get("message") or err.get("error") or str(err)
            except Exception:
                msg = resp.text[:300]
            logger.error(f"NovelAI HTTP {resp.status_code}: {msg}")
            await matcher.finish(
                Message([
                    MessageSegment.reply(event.message_id),
                    MessageSegment.text(f"❌ NovelAI 返回错误（HTTP {resp.status_code}）：{msg}"),
                ])
            )
            return

        try:
            img_bytes = _extract_image(resp)
        except RuntimeError as e:
            logger.error(f"NovelAI 响应解析失败：{e}")
            await matcher.finish(
                Message([
                    MessageSegment.reply(event.message_id),
                    MessageSegment.text(f"❌ {e}"),
                ])
            )
            return

        if not img_bytes or img_bytes[:4] != b"\x89PNG":
            await matcher.finish(
                Message([
                    MessageSegment.reply(event.message_id),
                    MessageSegment.text("❌ NovelAI 返回内容不是有效的 PNG 图片"),
                ])
            )
            return

        # === 发送图片：以合并转发方式发出，规避直发可能触发的风控风险 ===
        # 写入临时文件后用本地路径发送，消息体极短，规避超长 base64 被 OneBot 拒绝
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".png", prefix="ai_draw_")
        tmp.write(img_bytes)
        tmp.close()
        try:
            bot_name = "蓝色大肥鱼"
            try:
                bot_info = await bot.get_login_info()
                bot_name = bot_info.get("nickname", "蓝色大肥鱼")
            except Exception:
                pass
            group_id = getattr(event, "group_id", None)
            forward_msgs = [{
                "type": "node",
                "data": {
                    "name": bot_name,
                    "uin": bot.self_id,
                    "content": str(MessageSegment.image(tmp.name)),
                },
            }]
            await bot.call_api(
                "send_group_forward_msg",
                group_id=group_id,
                messages=forward_msgs,
            )
        except Exception as e:
            logger.error(f"ai画图 合并转发发送失败：{e}")
            await matcher.send(
                Message([
                    MessageSegment.reply(event.message_id),
                    MessageSegment.text("❌ 图片发送失败，可能是图片过大或网络异常，请稍后重试。"),
                ])
            )
        await matcher.finish()


# ========== 供「反推AI图」复用的核心出图函数 ==========
async def draw_prompt_to_image(bot, event, matcher, prompt: str, negative: str = "", extra_info: str = ""):
    """根据正面提示词直接调用 NovelAI 生成图片并以合并转发形式发送（与 ai画图 完全一致）。

    供 reverse_prompt 的「反推AI图」指令复用：尺寸/模型/用户设置复用 ai画图 逻辑、
    并发互斥复用 ai_draw_lock、发送方式同为合并转发。参数 prompt 为已反推/润色好的正面提示词；
    negative 为原图元数据中的负面提示词（留空则用默认 UC）；extra_info 为附加参数展示行，
    仅随合并转发显示，不进入出图请求。
    """
    negative = (negative or "").strip()
    extra_info = (extra_info or "").strip()
    api_key = _get_api_key()
    if not api_key:
        await matcher.finish(Message([
            MessageSegment.reply(event.message_id),
            MessageSegment.text("⚠️ NovelAI API Key 未配置，请联系管理员在 .env 中设置 NOVELAI_API_KEY"),
        ]))

    if ai_draw_lock.locked():
        await matcher.finish(Message([
            MessageSegment.reply(event.message_id),
            MessageSegment.text("⚠️ 当前有 ai画图 任务正在进行，请等待其完成后再试～"),
        ]))

    async with ai_draw_lock:
        payload = _build_payload(
            prompt, negative, _get_model(str(event.group_id)),
            DEFAULT_WIDTH, DEFAULT_HEIGHT, get_nai_draw_settings(str(event.user_id)),
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                resp = await client.post(NOVELAI_ENDPOINT, json=payload, headers=headers)
        except httpx.HTTPError as e:
            logger.error(f"NovelAI 请求失败：{e}")
            await matcher.finish(Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text(f"❌ 请求 NovelAI 失败：{e}"),
            ]))
            return
        if resp.status_code != 200:
            try:
                err = resp.json()
                msg = err.get("message") or err.get("error") or str(err)
            except Exception:
                msg = resp.text[:300]
            logger.error(f"NovelAI HTTP {resp.status_code}: {msg}")
            await matcher.finish(Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text(f"❌ NovelAI 返回错误（HTTP {resp.status_code}）：{msg}"),
            ]))
            return
        try:
            img_bytes = _extract_image(resp)
        except RuntimeError as e:
            logger.error(f"NovelAI 响应解析失败：{e}")
            await matcher.finish(Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text(f"❌ {e}"),
            ]))
            return
        if not img_bytes or img_bytes[:4] != b"\x89PNG":
            await matcher.finish(Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text("❌ NovelAI 返回内容不是有效的 PNG 图片"),
            ]))
            return
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".png", prefix="ai_draw_")
        tmp.write(img_bytes)
        tmp.close()
        try:
            bot_name = "蓝色大肥鱼"
            try:
                bot_info = await bot.get_login_info()
                bot_name = bot_info.get("nickname", "蓝色大肥鱼")
            except Exception:
                pass
            group_id = getattr(event, "group_id", None)
            prompt_text = f"提示词：\n{prompt}"
            if negative:
                prompt_text += f"\n\n负面提示词：\n{negative}"
            if extra_info:
                prompt_text += f"\n\n{extra_info}"
            forward_msgs = [
                {
                    "type": "node",
                    "data": {
                        "name": bot_name,
                        "uin": bot.self_id,
                        "content": str(MessageSegment.image(tmp.name)),
                    },
                },
                {
                    "type": "node",
                    "data": {
                        "name": bot_name,
                        "uin": bot.self_id,
                        "content": str(MessageSegment.text(prompt_text)),
                    },
                },
            ]
            await asyncio.wait_for(
                bot.call_api("send_group_forward_msg", group_id=group_id, messages=forward_msgs),
                timeout=90,
            )
        except Exception as e:
            logger.error(f"ai画图 合并转发发送失败：{e}")
            await matcher.send(Message([
                MessageSegment.reply(event.message_id),
                MessageSegment.text("❌ 图片发送失败，可能是图片过大或网络异常，请稍后重试。"),
            ]))
        await matcher.finish()


# ========== 开启 / 关闭 群聊 NovelAI 画图（仅超级用户） ==========

novelai_on_cmd = on_command(
    "开启ai画图",
    aliases={"开启ai生图", "开启ai绘画", "开启ai绘图"},
    permission=SUPERUSER,
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_on_cmd.handle()
async def handle_enable_novelai(matcher: Matcher, event: MessageEvent):
    """超级用户开启本群 ai画图 功能"""
    if isinstance(event, PrivateMessageEvent):
        await matcher.finish("请在群聊中发送此指令。")
    group_id = str(event.group_id)
    if is_novelai_group_enabled(group_id):
        await matcher.finish("ai画图 功能已经开启。")
    enable_novelai_group(group_id)
    await matcher.finish("✅ 已开启本群 ai画图 功能，发送 ai画图 <提示词> 即可使用！")


novelai_off_cmd = on_command(
    "关闭ai画图",
    aliases={"关闭ai生图", "关闭ai绘画", "关闭ai绘图"},
    permission=SUPERUSER,
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_off_cmd.handle()
async def handle_disable_novelai(matcher: Matcher, event: MessageEvent):
    """超级用户关闭本群 ai画图 功能"""
    if isinstance(event, PrivateMessageEvent):
        await matcher.finish("请在群聊中发送此指令。")
    group_id = str(event.group_id)
    if not is_novelai_group_enabled(group_id):
        await matcher.finish("ai画图 功能已经关闭。")
    disable_novelai_group(group_id)
    await matcher.finish("❌ 已关闭本群 ai画图 功能。")


# ========== ai画图 独立帮助指令 ==========

novelai_help_cmd = on_command(
    "ai画图帮助",
    aliases={"ai生图帮助", "ai绘画帮助", "ai绘图帮助"},
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_help_cmd.handle()
async def handle_novelai_help(matcher: Matcher, event: MessageEvent):
    """返回 ai画图 完整使用帮助（图片形式，与 lg帮助 风格一致）"""
    sections = [
        ("__text__", "仅群聊可用，默认关闭，需超级管理员开启。同一时间仅支持一个生成任务，进行中发送会提示等待。"),
        ("使用", [
            ("ai画图 [尺寸] <提示词>", "尺寸放最前：竖/横/方，或自定义 WxH（如 576x1024），或比例 a:b（如 9:16 / 20:9）；非 64 倍数自动取整，单边 64~1600"),
            ("ai生图 / ai绘画 / ai绘图", "ai画图 的别名"),
            ("ai画图 提示词 | 负面词", "用 | 分隔负面提示词"),
        ]),
        ("开启 / 关闭（仅超级用户）", [
            ("开启ai画图 / 关闭ai画图", "别名：开启ai生图…、关闭ai生图…"),
        ]),
        ("切换模型（仅超级用户）", [
            ("ai画图模型", "查看当前模型与全部可用列表"),
            ("ai画图模型 v4.5 / v4 / v5 / v5-curated", "切换模型（v4.5 / v4 / v5 / v5-curated 等）"),
            ("ai画图模型 v3 / v2 / furry", "切换至旧版 / 福瑞模型"),
        ]),
        ("查询额度（仅超级用户）", [
            ("ai画图额度 / ai画图余额", "查询账户剩余 Anlas 与 Opus 免费 V5 额度"),
        ]),
        ("个人设置（可配置生成参数，每人独立）", [
            ("ai画图设置", "查看本人当前 6 项生成参数（步数/引导/采样器/质量/UC/重缩放）"),
            ("ai画图设置 字段 值", "修改单个参数（不带值则查询该字段可设置范围），例：步数 25 / 引导 7.5 / 采样器 euler_a / 质量 关 / uc human_focus / 重缩放 0.04"),
            ("ai画图重置设置", "恢复本人全部默认参数"),
        ]),
        ("__text__", "默认尺寸 832×1216（竖屏），默认模型 nai-diffusion-4-5-curated。尺寸参数放最前：竖/横/方，或自定义 WxH（如 576x1024）、比例 a:b（如 9:16 / 20:9）；非 64 倍数会自动取整到最近的 64，单边限制 64~1600。不写尺寸则用竖屏。"),
    ]
    img_b64 = render_help_image("AI 画图帮助", sections, footer="AI 画图 · NovelAI")
    await matcher.finish(MessageSegment.image(f"base64://{img_b64}"))


# ========== ai画图模型 切换指令（仅超级用户） ==========

novelai_model_cmd = on_command(
    "ai画图模型",
    aliases={"ai绘画模型", "ai绘图模型", "切换ai画图模型"},
    permission=SUPERUSER,
    priority=5,
    block=True,
    force_whitespace=True,
)


def _model_alias(model: str) -> str:
    """返回模型名对应的别名（找不到则原样返回）"""
    for alias, raw in NOVELAI_MODEL_ALIASES.items():
        if raw == model:
            return alias
    return model


@novelai_model_cmd.handle()
async def handle_set_model(matcher: Matcher, event: MessageEvent, args: Message = CommandArg()):
    """超级用户切换本群 ai画图 模型；不带参数时列出当前模型与可用列表"""
    if isinstance(event, PrivateMessageEvent):
        await matcher.finish("请在群聊中发送此指令。")
    group_id = str(event.group_id)

    key = args.extract_plain_text().strip()
    if not key:
        cur = _get_model(group_id)
        lines = [
            f"当前本群 ai画图 模型：{cur}（别名 {_model_alias(cur)}）",
            "",
            "可用模型（发送「ai画图模型 <别名>」切换）：",
        ]
        for alias, raw in NOVELAI_MODEL_ALIASES.items():
            lines.append(f"  {alias}  ->  {raw}")
        lines.append("")
        lines.append("也可直接发送原始模型名，如：ai画图模型 nai-diffusion-3")
        await matcher.finish(Message([MessageSegment.text("\n".join(lines))]))

    resolved = _resolve_model(key)
    if not resolved:
        await matcher.finish(
            Message([MessageSegment.text(f"❌ 未知模型「{key}」，发送「ai画图模型」查看可用列表")])
        )

    set_novelai_model(group_id, resolved)
    await matcher.finish(
        Message([MessageSegment.text(f"✅ 已切换本群 ai画图 模型为 {resolved}（别名 {_model_alias(resolved)}）")])
    )


# ========== ai画图额度 查询指令（仅超级用户） ==========

novelai_balance_cmd = on_command(
    "ai画图额度",
    aliases={"ai生图额度", "ai绘画额度", "ai绘图额度", "ai画图余额",
             "ai生图限制", "ai绘画限制", "ai绘图限制", "ai画图免费额度"},
    permission=SUPERUSER,
    priority=5,
    block=True,
    force_whitespace=True,
)


def _fmt_ts(ms) -> str:
    """将毫秒时间戳转为可读日期，无法解析则返回原值字符串"""
    try:
        ts = float(ms)
        if ts > 1e12:  # 毫秒级
            ts /= 1000
        import datetime
        return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ms)


def _fmt_duration(ms) -> str:
    """将毫秒时长转为可读字符串"""
    try:
        s = float(ms) / 1000.0
    except Exception:
        return str(ms)
    if s < 60:
        return f"{s:.0f} 秒"
    if s < 3600:
        return f"{s / 60:.1f} 分钟"
    if s < 86400:
        return f"{s / 3600:.1f} 小时"
    return f"{s / 86400:.1f} 天"


async def _fetch_subscription() -> dict:
    """拉取 NovelAI 订阅信息，失败抛 RuntimeError"""
    api_key = _get_api_key()
    if not api_key:
        raise RuntimeError("NovelAI API Key 未配置，无法查询额度")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": _NOVELAI_UA,
    }
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.get(NOVELAI_ACCOUNT_ENDPOINT, headers=headers)
    except httpx.HTTPError as e:
        logger.error(f"NovelAI 额度查询请求失败：{e}")
        raise RuntimeError(f"请求 NovelAI 失败：{e}")
    if resp.status_code != 200:
        try:
            err = resp.json()
            msg = err.get("message") or err.get("error") or str(err)
        except Exception:
            msg = resp.text[:300]
        logger.error(f"NovelAI 额度查询 HTTP {resp.status_code}: {msg}")
        raise RuntimeError(f"额度查询失败（HTTP {resp.status_code}）：{msg}")
    try:
        return resp.json()
    except Exception:
        raise RuntimeError("无法解析 NovelAI 返回的订阅数据")


@novelai_balance_cmd.handle()
async def handle_novelai_balance(matcher: Matcher, event: MessageEvent):
    """超级用户查询 NovelAI 账户剩余 Anlas 额度与 Opus 免费 V5 世代额度"""
    try:
        data = await _fetch_subscription()
    except RuntimeError as e:
        # 仅记录日志，不发送任何文本（按「只发图片、不要失败保底」的约定）
        logger.error(f"ai画图额度 查询失败：{e}")
        await matcher.finish()
        return

    tier = data.get("tier", 0)
    tier_name = (data.get("tier_name") or data.get("tierName")
                 or _TIER_NAMES.get(tier) or f"tier{tier}")
    training = data.get("trainingStepsLeft") or data.get("training_steps_left") or {}
    fixed = int(training.get("fixedTrainingStepsLeft") or training.get("fixed_training_steps_left") or 0)
    purchased = int(training.get("purchasedTrainingSteps") or training.get("purchased_training_steps") or 0)
    total = fixed + purchased
    expires = data.get("expiresAt") or data.get("expires_at")

    usage = data.get("usage") or {}
    percent = usage.get("percent")
    is_negative = usage.get("isNegative", False)
    next_ms = usage.get("timeUntilNextPercent")

    # 组装为图片返回（与 ai画图帮助 风格一致）
    remaining = round(percent / 100.0 * _FREE_V5_FULL_IMAGES) if percent is not None else None

    account_block = (
        "💰 NovelAI 账户额度\n"
        f"订阅档位：{tier_name}（tier {tier}）\n"
        f"剩余 Anlas：{total}\n"
        f"  · 包月固定：{fixed}\n"
        f"  · 额外购买：{purchased}"
    )
    if expires is not None:
        account_block += f"\n订阅到期：{_fmt_ts(expires)}"

    free_lines = ["🎯 Opus 免费 V5 世代额度"]
    if remaining is not None:
        free_lines.append(f"免费额度剩余：{percent}%（约 {remaining} 张图片）")
    else:
        free_lines.append("免费额度：暂无数据")
    if is_negative:
        free_lines.append("⚠️ 已透支，超出部分将消耗 Anlas 生成")
    if next_ms is not None:
        free_lines.append(f"距离下次自动补足：{_fmt_duration(next_ms)}后")
    free_lines.append(
        f"（张数按标准 V5 正常分辨率 28 步估算，满额约 {_FREE_V5_FULL_IMAGES} 张；实际随分辨率/步数变化）"
    )
    free_block = "\n".join(free_lines)

    sections = [
        ("__text__", account_block),
        ("__text__", free_block),
    ]
    # 只返回图片：渲染/发送失败仅记录日志，不发送任何文本（无失败保底）
    try:
        img_b64 = render_help_image("AI 画图额度", sections, footer="AI 画图 · NovelAI")
        # 写入临时文件后用本地路径发送，避免超长 base64 在部分 OneBot 实现下
        # 被拆分为「图片 + 一段 base64 文本」两条消息
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".png", prefix="ai_quota_")
        tmp.write(base64.b64decode(img_b64))
        tmp.close()
        # 用 send 而非 finish：finish 会主动抛 FinishedException 终止 matcher，
        # 放进 try 会被当成「渲染/发送失败」误记一条假错误日志
        await matcher.send(MessageSegment.image(tmp.name))
    except Exception as e:
        logger.error(f"ai画图额度 图片渲染/发送失败：{e}")


# ========== 用户级画图设置（查看 / 修改 / 重置，仿 everpic 的 everpic设置） ==========

def _parse_nai_setting_value(spec: dict, raw: str):
    """解析设置值，返回 (value, error_msg)。error_msg 非空表示失败。"""
    t = spec["type"]
    if t == bool:
        r = raw.strip().lower()
        if r in ("true", "开", "on", "1", "yes", "是"):
            return True, ""
        if r in ("false", "关", "off", "0", "no", "否"):
            return False, ""
        return None, "需要布尔值（开/关 或 true/false）"
    if t == "enum":
        r = raw.strip().lower()
        if r not in spec["choices"]:
            return None, f"可选值：{', '.join(sorted(spec['choices']))}"
        return r, ""
    # int / float
    try:
        value = t(raw)
    except ValueError:
        return None, f"需要 {t.__name__} 类型"
    if value < spec["min"] or value > spec["max"]:
        return None, f"范围：{spec['min']} ~ {spec['max']}"
    return value, ""


def _describe_nai_field_range(spec: dict) -> str:
    """返回该字段可设置范围的文字说明"""
    t = spec["type"]
    if t == "enum":
        return "可选值: " + "、".join(sorted(spec["choices"]))
    if t == bool:
        return "可选值: 开 / 关（也可用 true / false）"
    unit = "（整数）" if t is int else "（小数）"
    return f"取值范围: {spec['min']} ~ {spec['max']}{unit}"


novelai_settings_cmd = on_command(
    "ai画图设置",
    aliases={"ai生图设置", "ai绘画设置", "ai绘图设置"},
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_settings_cmd.handle()
async def handle_nai_settings(matcher: Matcher, event: MessageEvent, args: Message = CommandArg()):
    """查看 / 修改用户画图设置；无参数查看，带「字段 值」修改单个字段"""
    user_id = str(event.user_id)
    raw = args.extract_plain_text().strip()

    # 无参数：查看
    if not raw:
        s = get_nai_draw_settings(user_id)
        lines = [
            "⚙️ 你的 AI 画图设置：",
            f"  Steps: {s['steps']}",
            f"  Prompt Guidance (CFG): {s['scale']}",
            f"  Sampler: {s['sampler']}",
            f"  Quality Tags: {'开' if s['quality_toggle'] else '关'}",
            f"  UC Preset: {s['uc_preset']}",
            f"  Prompt Guidance Rescale: {s['cfg_rescale']}",
            "",
            "修改: ai画图设置 字段名 值",
            "重置: ai画图重置设置",
            "字段名: 步数(steps) / 引导(scale) / 采样器(sampler) / 质量(quality) / uc / 重缩放(rescale)",
            "查询某字段可设置范围: ai画图设置 字段名（不带值）",
        ]
        await matcher.finish(Message([MessageSegment.text("\n".join(lines))]))

    # 带参数：修改 字段 值
    parts = raw.split(maxsplit=1)
    if len(parts) == 1:
        # 仅给出字段名（不带值）-> 查询该字段可设置范围
        field = _resolve_nai_field(parts[0])
        if not field:
            await matcher.finish(Message([MessageSegment.text(
                f"未知字段「{parts[0]}」\n可用字段: 步数(steps) / 引导(scale) / 采样器(sampler) / 质量(quality) / uc / 重缩放(rescale)"
            )]))
        spec = NAI_SETTING_FIELDS[field]
        cur = get_nai_draw_settings(user_id)[field]
        await matcher.finish(Message([MessageSegment.text(
            f"🔍 {spec['label']} ({field})\n{_describe_nai_field_range(spec)}\n当前值: {cur}\n设置: ai画图设置 {parts[0]} <值>"
        )]))
    # 字段 + 值 -> 修改
    field = _resolve_nai_field(parts[0])
    if not field:
        await matcher.finish(
            Message([MessageSegment.text(
                f"未知字段「{parts[0]}」\n可用字段: 步数(steps) / 引导(scale) / 采样器(sampler) / 质量(quality) / uc / 重缩放(rescale)"
            )])
        )
    value, err = _parse_nai_setting_value(NAI_SETTING_FIELDS[field], parts[1])
    if err:
        await matcher.finish(
            Message([MessageSegment.text(f"❌ {NAI_SETTING_FIELDS[field]['label']} {err}")])
        )
    new_s = update_nai_draw_setting(user_id, field, value)
    await matcher.finish(
        Message([MessageSegment.text(f"✅ {NAI_SETTING_FIELDS[field]['label']} 已设置为: {value}")])
    )


novelai_reset_settings_cmd = on_command(
    "ai画图重置设置",
    aliases={"ai生图重置设置", "ai绘画重置设置", "ai绘图重置设置"},
    priority=5,
    block=True,
    force_whitespace=True,
)


@novelai_reset_settings_cmd.handle()
async def handle_nai_reset_settings(matcher: Matcher, event: MessageEvent):
    """重置用户画图设置为默认"""
    reset_nai_draw_settings(str(event.user_id))
    await matcher.finish(Message([MessageSegment.text("✅ AI 画图设置已重置为默认值")]))
