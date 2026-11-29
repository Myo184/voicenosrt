#@title ✨ YF TTS — Burmese AI Voice Studio ကို စတင်အသုံးပြုရန် (Play နှိပ်ပါ) { display-mode: "form" }
#@markdown ဤနေရာတွင် Code များကို ကြည့်ရန်မလိုပါ။ **ဘယ်ဘက်ရှိ Play ခလုတ်ကို နှိပ်လိုက်ရုံဖြင့်** စတင်အသုံးပြုနိုင်ပါသည်။

# ==========================================================
# 1. INSTALL PACKAGES (VERSION-LOCKED / REPRODUCIBLE)
# ==========================================================
import subprocess
import sys
import os
from importlib.metadata import version as package_version, PackageNotFoundError

# One-click Colab setup:
# Do NOT reinstall Colab's preloaded NumPy/Torch/TorchAudio/SciPy/Numba stack.
# Replacing those compiled packages inside a running kernel causes mixed binary
# errors. Install only the app-level packages that this script needs directly.
LOCKED_PACKAGES = [
    "voxcpm==2.0.3",
    "soundfile==0.14.0",
    "gradio==6.26.0",
    "pydub==0.25.1",
    "pymongo==4.15.3",
    "dnspython==2.8.0",
]

print("🔧 YF TTS packages များကို စစ်ဆေးတပ်ဆင်နေပါသည်...")

# Freeze Colab's already-installed compiled stack before pip resolves VoxCPM's
# dependencies. This prevents indirect NumPy/Torch upgrades inside the live
# kernel while still allowing missing app packages to be installed.
_COMPILED_STACK = [
    "numpy",
    "torch",
    "torchaudio",
    "torchvision",
    "scipy",
    "numba",
    "pandas",
    "scikit-learn",
]
_CONSTRAINTS_PATH = "/tmp/yf_tts_colab_constraints.txt"
_constraints = []
for _package in _COMPILED_STACK:
    try:
        _constraints.append(f"{_package}=={package_version(_package)}")
    except PackageNotFoundError:
        pass
with open(_CONSTRAINTS_PATH, "w", encoding="utf-8") as _constraints_file:
    _constraints_file.write("\n".join(_constraints) + "\n")

print("🔒 Colab compiled stack locked:", ", ".join(_constraints))
subprocess.check_call([
    sys.executable,
    "-m",
    "pip",
    "install",
    "--quiet",
    "--no-cache-dir",
    "--upgrade-strategy",
    "only-if-needed",
    "--constraint",
    _CONSTRAINTS_PATH,
    *LOCKED_PACKAGES,
])
print("✅ Package setup ပြီးပါပြီ — app ကို ဆက်လက်စတင်နေပါသည်။")

# ==========================================================
# 2. SECURE LIVE LICENSE VERIFICATION ENGINE
# ==========================================================
import os
import gc
import re
import time
import base64
import json
import datetime
import hashlib
import traceback
import unicodedata
import torch
import numpy as np
import soundfile as sf
import gradio as gr
from pydub import AudioSegment
from pymongo import MongoClient
from pymongo.errors import PyMongoError
from voxcpm import VoxCPM

# 🔒 Standard Clean Base64 Token (Database Password/URI ကို plain text မပေါ်အောင် encode ထားခြင်း)
_SEC_TOKEN = "bW9uZ29kYitzcnY6Ly9teW93aW5obGFpbmcxODRfZGJfdXNlcjp4TmtRMVJhSXYwSUZpRG1PQGNsdXN0ZXIwLnplemhrZ2IubW9uZ29kYi5uZXQvP2FwcE5hbWU9Q2x1c3RlcjA="
_DB_NAME = "vip_portal"
_COL_NAME = "vip_licenses"
_SETTINGS_COL_NAME = os.getenv("MONGODB_SETTINGS_COLLECTION", "vip_global_settings").strip()
_USAGE_COL_NAME = os.getenv("MONGODB_USAGE_COLLECTION", "vip_usage_history").strip()
DEFAULT_TOTAL_CHARACTER_QUOTA = 100_000  # old VIP records မှာ quota fields မရှိသေးရင် fallback
UNLIMITED_QUOTA_SENTINEL = -1  # UI state only; MongoDB uses unlimited_character_quota=True

def _get_secure_client():
    raw_uri = base64.b64decode(_SEC_TOKEN.encode("utf-8")).decode("utf-8")
    return MongoClient(
        raw_uri,
        serverSelectionTimeoutMS=4000,
        connectTimeoutMS=4000,
        socketTimeoutMS=5000,
        appname="VoxCPM2-User-Client"
    )


def _device_hashes(device_fingerprint):
    """Return primary plus legacy hashes so existing bound devices migrate safely."""
    token = (device_fingerprint or "").strip()
    if not token:
        return []
    candidates = [token]
    try:
        packed = json.loads(token)
        if isinstance(packed, dict) and packed.get("primary"):
            candidates = [str(packed["primary"])]
            legacy = packed.get("legacy")
            if isinstance(legacy, (list, tuple)):
                candidates.extend(str(v) for v in legacy if v)
            elif legacy:
                candidates.append(str(legacy))
    except (TypeError, ValueError, json.JSONDecodeError):
        pass
    hashes = []
    for candidate in candidates:
        digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
        if digest not in hashes:
            hashes.append(digest)
    return hashes


def _device_hash(device_fingerprint):
    hashes = _device_hashes(device_fingerprint)
    return hashes[0] if hashes else ""


def _runtime_settings(collection):
    """Read shared runtime switches from the Admin portal settings collection."""
    defaults = {
        "device_lock_enabled": True,
        "maintenance_mode": False,
        "maintenance_message": "System maintenance လုပ်နေပါသည်။ ခဏနောက်မှ ပြန်စမ်းပါ။",
    }
    try:
        settings = collection.database[_SETTINGS_COL_NAME].find_one({"_id": "global"}) or {}
        result = dict(defaults)
        result.update({k: settings.get(k, v) for k, v in defaults.items()})
        result["device_lock_enabled"] = True  # Voice VIP device lock is mandatory
        result["maintenance_mode"] = bool(result["maintenance_mode"])
        result["maintenance_message"] = str(result.get("maintenance_message") or defaults["maintenance_message"])
        return result
    except Exception:
        return defaults


def _device_lock_is_enabled(collection):
    # Voice VIP is intentionally one browser/device only. Admin reset releases a key.
    return True


def _maintenance_block(collection):
    settings = _runtime_settings(collection)
    if settings.get("maintenance_mode"):
        return True, str(settings.get("maintenance_message") or "System maintenance လုပ်နေပါသည်။ ခဏနောက်မှ ပြန်စမ်းပါ။")
    return False, ""


def _bind_or_check_device(collection, record, device_fingerprint):
    """Bind a VIP key to the first device when the Admin Device Lock switch is ON."""
    if not _device_lock_is_enabled(collection):
        return True, ""

    token_hashes = _device_hashes(device_fingerprint)
    if not token_hashes:
        return False, "❌ Device ID မရရှိပါ။ Browser ကို refresh လုပ်ပြီး VIP Key ကို ပြန် Verify လုပ်ပါ။"

    primary_hash = token_hashes[0]
    saved_hash = str(record.get("device_id_hash") or "").strip()
    now = datetime.datetime.now(datetime.timezone.utc)

    if saved_hash:
        if saved_hash not in token_hashes:
            return False, "❌ ဤ VIP Key သည် အခြား Device တွင် ချိတ်ဆက်ပြီးသားဖြစ်ပါသည်။ Admin ထံမှ Device Reset တောင်းပါ။"
        # Migrate a legacy hash to the current primary fingerprint if needed.
        collection.update_one(
            {"_id": record["_id"]},
            {"$set": {"device_id_hash": primary_hash, "last_device_used_at": now}},
        )
        return True, ""

    # First device wins atomically. If another request binds first, reload and compare.
    updated = collection.find_one_and_update(
        {
            "_id": record["_id"],
            "$or": [
                {"device_id_hash": {"$exists": False}},
                {"device_id_hash": ""},
                {"device_id_hash": None},
            ],
        },
        {
            "$set": {
                "device_id_hash": primary_hash,
                "device_bound_at": now,
                "last_device_used_at": now,
            }
        },
        return_document=True,
    )
    if updated:
        return True, "✅ Device Registered"

    latest = collection.find_one({"_id": record["_id"]}, {"device_id_hash": 1}) or {}
    if str(latest.get("device_id_hash") or "") in token_hashes:
        return True, ""
    return False, "❌ ဤ VIP Key သည် အခြား Device တွင် ချိတ်ဆက်ပြီးသားဖြစ်ပါသည်။ Admin ထံမှ Device Reset တောင်းပါ။"

def _normalize_quota_record(collection, record):
    """
    Normalize VIP quota state and return (total, used, remaining).

    For unlimited VIP keys:
      total = UNLIMITED_QUOTA_SENTINEL
      remaining = UNLIMITED_QUOTA_SENTINEL
    MongoDB itself stores unlimited_character_quota=True.
    """
    unlimited = bool(record.get("unlimited_character_quota", False))

    try:
        used = int(record.get("used_characters", 0) or 0)
    except (TypeError, ValueError):
        used = 0
    used = max(0, used)

    if unlimited:
        collection.update_one(
            {"_id": record["_id"]},
            {
                "$set": {
                    "unlimited_character_quota": True,
                    "used_characters": used,
                },
                "$unset": {
                    "total_character_quota": "",
                    "remaining_characters": "",
                },
            },
        )
        return UNLIMITED_QUOTA_SENTINEL, used, UNLIMITED_QUOTA_SENTINEL

    try:
        total = int(record.get("total_character_quota", DEFAULT_TOTAL_CHARACTER_QUOTA) or DEFAULT_TOTAL_CHARACTER_QUOTA)
    except (TypeError, ValueError):
        total = DEFAULT_TOTAL_CHARACTER_QUOTA
    total = max(1, total)
    used = min(used, total)

    try:
        remaining = int(record.get("remaining_characters", total - used))
    except (TypeError, ValueError):
        remaining = total - used
    remaining = max(0, min(remaining, total - used))

    collection.update_one(
        {"_id": record["_id"]},
        {"$set": {
            "unlimited_character_quota": False,
            "total_character_quota": total,
            "used_characters": used,
            "remaining_characters": remaining,
        }},
    )
    return total, used, remaining


def verify_vip_license(key_str, device_fingerprint):
    """
    Return (is_valid, message, total_quota, used, remaining).

    total_quota / remaining are -1 when the VIP key has unlimited character quota.
    VIP is still restricted by expiry date and one device fingerprint.
    """
    if not key_str or not key_str.strip():
        return False, "❌ VIP License Key ထည့်သွင်းပေးပါရန်", 0, 0, 0

    clean_key = key_str.strip()
    client = None

    try:
        client = _get_secure_client()
        collection = client[_DB_NAME][_COL_NAME]
        maintenance_on, maintenance_message = _maintenance_block(collection)
        if maintenance_on:
            return False, f"🛠️ {maintenance_message}", 0, 0, 0

        record = collection.find_one({"vip_key": clean_key})

        if not record:
            return False, "❌ ဤ VIP Key သည် မရှိပါ၊ ဖျက်ပြီးသားဖြစ်ပါသည် သို့မဟုတ် သက်တမ်းကုန်ပြီး Auto Delete ဖြစ်သွားပါပြီ", 0, 0, 0

        if record.get("status") != "active":
            return False, "❌ ဤ VIP Key သည် အသုံးပြုခွင့် ပိတ်ထားခံရပါသည်", 0, 0, 0

        expires_at = record.get("expires_at")
        now = datetime.datetime.now(datetime.timezone.utc)
        if not expires_at:
            return False, "❌ VIP သက်တမ်း အချက်အလက် မမှန်ကန်ပါ", 0, 0, 0
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
        if now > expires_at:
            return False, f"⌛ သင့် VIP သက်တမ်းသည် ({expires_at.strftime('%Y-%m-%d')}) တွင် ကုန်ဆုံးသွားပါပြီ", 0, 0, 0

        device_ok, device_msg = _bind_or_check_device(collection, record, device_fingerprint)
        if not device_ok:
            return False, device_msg, 0, 0, 0

        record = collection.find_one({"_id": record["_id"]}) or record
        total, used, remaining = _normalize_quota_record(collection, record)
        unlimited = total == UNLIMITED_QUOTA_SENTINEL

        days_left = max(0, (expires_at.date() - now.date()).days)
        user_name = record.get("user_name", "VIP Member")

        if unlimited:
            quota_line = f"♾️ Character Quota: **Unlimited** · Used: **{used:,}**"
        else:
            quota_line = (
                f"🔤 Total Quota: **{total:,}** · Used: **{used:,}** · "
                f"Remaining: **{remaining:,}**"
            )

        msg = (
            f"👑 VIP Access အတည်ပြုပြီးပါပြီ!  \n"
            f"အသုံးပြုသူ: **{user_name}** · သက်တမ်းကျန်: **{days_left} ရက်**  \n"
            f"{quota_line}"
        )
        return True, msg, total, used, remaining

    except PyMongoError:
        return False, "❌ Database ချိတ်ဆက်၍ မရပါ။ အင်တာနက်လိုင်းကို စစ်ဆေးပေးပါ", 0, 0, 0
    except Exception as e:
        return False, f"❌ စစ်ဆေးမှု မအောင်မြင်ပါ: {str(e)}", 0, 0, 0
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def quota_counter_html(text, total_quota, remaining_quota):
    text = text or ""
    request_chars = len(text.strip())

    try:
        total = int(total_quota)
    except (TypeError, ValueError):
        total = 0
    try:
        remaining = int(remaining_quota)
    except (TypeError, ValueError):
        remaining = 0

    if total == UNLIMITED_QUOTA_SENTINEL:
        return (
            '<div class="char-counter ok">'
            f'♾️ Character Quota <b>Unlimited</b> · ယခု Generate: <b>{request_chars:,}</b> characters'
            '</div>'
        )

    if total <= 0:
        return (
            '<div class="char-counter neutral">'
            f'📝 ယခုစာသား <b>{request_chars:,}</b> characters · VIP Key ကို Verify လုပ်ပြီး Quota ကို ရယူပါ'
            '</div>'
        )

    used = max(0, total - remaining)
    if request_chars > remaining:
        return (
            '<div class="char-counter over">'
            f'🚫 ယခုစာသား <b>{request_chars:,}</b> · Remaining <b>{remaining:,}</b> · '
            f'Quota မလုံလောက်ပါ (<b>{request_chars - remaining:,}</b> လုံးလိုအပ်နေသေးသည်)'
            '</div>'
        )

    return (
        '<div class="char-counter ok">'
        f'🔤 Total <b>{total:,}</b> · Used <b>{used:,}</b> · Remaining <b>{remaining:,}</b> · '
        f'ယခု Generate: <b>{request_chars:,}</b>'
        '</div>'
    )


def verify_vip_for_ui(vip_key, device_fingerprint, text):
    is_valid, msg, total, used, remaining = verify_vip_license(vip_key, device_fingerprint)
    if not is_valid:
        return msg, 0, 0, quota_counter_html(text, 0, 0)
    return msg, total, remaining, quota_counter_html(text, total, remaining)


def wizard_progress_html(current_step):
    labels = ["VIP Key", "စာသား", "နမူနာအသံ", "Result"]
    cards = []
    for step, label in enumerate(labels, start=1):
        state = "active" if step == current_step else ("done" if step < current_step else "")
        marker = "✓" if step < current_step else str(step)
        cards.append(
            f'<div class="wizard-step {state}"><span class="wizard-dot">{marker}</span>'
            f'<span class="wizard-label">{label}</span></div>'
        )
    return '<div class="wizard-progress">' + ''.join(cards) + '</div>'


def loading_flow_html():
    return """
    <div class="loading-flow">
      <div class="pulse-orb"><span></span></div>
      <div><b>အသံ ပြုလုပ်နေပါသည်…</b><p>နမူနာအသံကို ခွဲခြမ်းပြီး စာသားတိုင်းကို အသံပြောင်းနေပါသည်။</p></div>
      <div class="loading-track"><i></i></div>
      <div class="loading-steps"><span>1. Voice analyse</span><span>2. Clone</span><span>3. MP3</span></div>
    </div>
    """


def verify_and_open_text_step(vip_key, device_fingerprint, text):
    is_valid, msg, total, used, remaining = verify_vip_license(vip_key, device_fingerprint)
    if not is_valid:
        return msg, 0, 0, quota_counter_html(text, 0, 0), gr.update(visible=True), gr.update(visible=False), wizard_progress_html(1)
    return msg, total, remaining, quota_counter_html(text, total, remaining), gr.update(visible=False), gr.update(visible=True), wizard_progress_html(2)


def open_voice_step(text):
    if not (text or "").strip():
        return "⚠️ ဖတ်စေလိုသော စာသားကို အရင်ထည့်ပေးပါ။", gr.update(visible=True), gr.update(visible=False), wizard_progress_html(2)
    return "✅ စာသားထည့်ပြီးပါပြီ။ နမူနာအသံကို တင်ပေးပါ။", gr.update(visible=False), gr.update(visible=True), wizard_progress_html(3)


def open_result_step():
    return (
        gr.update(visible=False), gr.update(visible=True), wizard_progress_html(4),
        gr.update(value=loading_flow_html(), visible=True),
        "⏳ အသံဖိုင်ကို ပြုလုပ်နေပါသည်…",
        gr.update(interactive=False),
    )


def hide_loading_flow():
    return gr.update(visible=False)


def finish_generation_ui():
    return gr.update(visible=False), gr.update(interactive=True)


def start_another_generation(total_quota, remaining_quota):
    """Return to STEP 02 while keeping the already-verified VIP session."""
    return (
        gr.update(visible=False),              # result_step
        gr.update(visible=True),               # text_step
        gr.update(visible=False),              # voice_step
        wizard_progress_html(2),
        "",                                   # text_in
        quota_counter_html("", total_quota, remaining_quota),
        "",                                   # text_step_status
        None,                                 # audio_preview
        gr.update(value=None, visible=False),  # download_button
        "စာသားအသစ်ကို ထည့်ပြီး နောက်တစ်ပုဒ် စတင်နိုင်ပါပြီ။",
        gr.update(visible=False),              # loading_flow
        None,                                 # audio_in
        gr.update(value=None, visible=False),  # SRT
        gr.update(value=None, visible=False),  # ZIP
    )


def update_quota_counter(text, total_quota, remaining_quota):
    return quota_counter_html(text, total_quota, remaining_quota)


def reserve_vip_quota(vip_key, device_fingerprint, request_chars):
    """
    Atomically reserve character usage for the bound device.

    Finite VIP: checks and deducts remaining_characters.
    Unlimited VIP: never blocks by character count; only increments used_characters
    for usage reporting.
    """
    client = None
    try:
        client = _get_secure_client()
        collection = client[_DB_NAME][_COL_NAME]
        maintenance_on, maintenance_message = _maintenance_block(collection)
        if maintenance_on:
            return False, f"🛠️ {maintenance_message}", 0, 0, 0

        record = collection.find_one({"vip_key": vip_key})
        if not record:
            return False, "❌ VIP Key မတွေ့ပါ။ သက်တမ်းကုန်ပြီး Auto Delete ဖြစ်ထားနိုင်ပါသည်။", 0, 0, 0

        now = datetime.datetime.now(datetime.timezone.utc)
        expires_at = record.get("expires_at")
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=datetime.timezone.utc)
        if not expires_at or now > expires_at:
            return False, "⌛ VIP Key သက်တမ်းကုန်ဆုံးသွားပါပြီ။", 0, 0, 0

        device_ok, device_msg = _bind_or_check_device(collection, record, device_fingerprint)
        if not device_ok:
            return False, device_msg, 0, 0, 0

        device_lock_enabled = _device_lock_is_enabled(collection)
        token_hashes = _device_hashes(device_fingerprint) if device_lock_enabled else []
        record = collection.find_one({"_id": record["_id"]}) or record
        total, used, remaining = _normalize_quota_record(collection, record)

        if request_chars <= 0:
            return False, "❌ အသုံးပြုမည့်စာသား မရှိပါ။", total, used, remaining

        unlimited = total == UNLIMITED_QUOTA_SENTINEL

        if unlimited:
            unlimited_query = {
                "vip_key": vip_key,
                "status": "active",
                "expires_at": {"$gte": now},
                "unlimited_character_quota": True,
            }
            if device_lock_enabled:
                unlimited_query["device_id_hash"] = {"$in": token_hashes}
            updated = collection.find_one_and_update(
                unlimited_query,
                {
                    "$inc": {"used_characters": int(request_chars)},
                    "$set": {
                        "last_used_at": now,
                        "last_device_used_at": now,
                    },
                },
                return_document=True,
            )
            if not updated:
                return False, "🚫 Unlimited VIP Device/Expiry စစ်ဆေးမှု မအောင်မြင်ပါ။", total, used, remaining

            total, used, remaining = _normalize_quota_record(collection, updated)
            return True, "", total, used, remaining

        quota_query = {
            "vip_key": vip_key,
            "status": "active",
            "expires_at": {"$gte": now},
            "unlimited_character_quota": {"$ne": True},
            "remaining_characters": {"$gte": int(request_chars)},
        }
        if device_lock_enabled:
            quota_query["device_id_hash"] = {"$in": token_hashes}
        updated = collection.find_one_and_update(
            quota_query,
            {
                "$inc": {
                    "used_characters": int(request_chars),
                    "remaining_characters": -int(request_chars),
                },
                "$set": {
                    "last_used_at": now,
                    "last_device_used_at": now,
                },
            },
            return_document=True,
        )
        if not updated:
            latest = collection.find_one({"vip_key": vip_key}) or record
            total, used, remaining = _normalize_quota_record(collection, latest)
            return False, (
                f"🚫 Total Character Quota မလုံလောက်ပါ သို့မဟုတ် Device/Expiry စစ်ဆေးမှု မအောင်မြင်ပါ။  \n"
                f"လိုအပ်: **{request_chars:,}** · Remaining: **{remaining:,}**"
            ), total, used, remaining

        total, used, remaining = _normalize_quota_record(collection, updated)
        return True, "", total, used, remaining

    except Exception as e:
        return False, f"❌ Quota/Device စစ်ဆေးမှု မအောင်မြင်ပါ: {e}", 0, 0, 0
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def release_vip_quota(vip_key, request_chars):
    """Refund reserved usage when no audio was produced."""
    client = None
    try:
        client = _get_secure_client()
        collection = client[_DB_NAME][_COL_NAME]
        record = collection.find_one({"vip_key": vip_key})
        if not record:
            return

        total, used, remaining = _normalize_quota_record(collection, record)
        refund = min(int(request_chars), used)
        if refund <= 0:
            return

        if total == UNLIMITED_QUOTA_SENTINEL:
            update = {
                "$inc": {"used_characters": -refund},
                "$set": {"last_refund_at": datetime.datetime.now(datetime.timezone.utc)},
            }
        else:
            update = {
                "$inc": {
                    "used_characters": -refund,
                    "remaining_characters": refund,
                },
                "$set": {"last_refund_at": datetime.datetime.now(datetime.timezone.utc)},
            }

        collection.update_one({"vip_key": vip_key}, update)

    except Exception as e:
        print(f"[QUOTA REFUND ERROR] {type(e).__name__}: {e}")
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


def record_voice_usage(vip_key, characters, status, output_type, duration_seconds=0.0, error="", job_id=""):
    """Best-effort audit log for the Admin Voice Usage History table."""
    client = None
    try:
        client = _get_secure_client()
        db = client[_DB_NAME]
        vip_record = db[_COL_NAME].find_one(
            {"vip_key": (vip_key or "").strip()},
            {"user_name": 1, "generated_by": 1},
        ) or {}
        doc = {
            "created_at": datetime.datetime.now(datetime.timezone.utc),
            "user_name": str(vip_record.get("user_name", "VIP Member")),
            "vip_key": (vip_key or "").strip(),
            "characters": max(0, int(characters or 0)),
            "status": str(status or ""),
            "output_type": str(output_type or ""),
            "duration_seconds": max(0.0, float(duration_seconds or 0.0)),
            "error": str(error or "")[:4000],
            "generated_by": str(vip_record.get("generated_by", "")),
        }
        if job_id:
            doc["job_id"] = str(job_id)
        db[_USAGE_COL_NAME].insert_one(doc)
    except Exception as exc:
        print(f"[USAGE LOG WARNING] {type(exc).__name__}: {exc}")
    finally:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass


# ==========================================================
# 3. LOAD VOXCPM2 MODEL ON GPU
# ==========================================================
device = "cuda" if torch.cuda.is_available() else "cpu"
print(f"🚀 Running on Device: {device.upper()}")
print("⏳ VoxCPM2 Model ကို GPU ပေါ်သို့ စတင်ဆွဲတင်နေပါသည်...")
# Colab Tesla T4 cannot reliably run VoxCPM2's torch.compile warm-up
# (bfloat16/Dynamo tracing). Eager mode is slower to start generating but stable.
model = VoxCPM.from_pretrained(
    "openbmb/VoxCPM2",
    load_denoiser=False,
    optimize=False,
)
print("✅ VoxCPM2 Model Loaded Successfully (Ready for 30+ Mins Audio)!")

def _hard_split_unicode(segment, max_chars):
    """Split overlong Burmese text without leaving combining marks at a chunk start."""
    segment = (segment or "").strip()
    out = []
    while len(segment) > max_chars:
        window = segment[: max_chars + 1]
        # Prefer a natural boundary near the end of the window.
        candidates = [window.rfind(" "), window.rfind("၊"), window.rfind("-")]
        boundary = max(candidates)
        if boundary < max(12, int(max_chars * 0.55)):
            boundary = max_chars
        else:
            boundary += 1

        # Do not cut immediately before Myanmar combining marks.
        while boundary < len(segment) and unicodedata.category(segment[boundary]).startswith("M"):
            boundary += 1

        piece = segment[:boundary].strip()
        if piece:
            out.append(piece)
        segment = segment[boundary:].strip()
    if segment:
        out.append(segment)
    return out


def split_burmese_text_long(text, max_chars=90):
    """Sentence-aware splitter with a hard Unicode-safe fallback for Burmese text."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return []
    max_chars = max(30, int(max_chars or 90))

    # Keep Myanmar sentence/comma punctuation with the preceding phrase.
    parts = re.split(r'(?<=[။၊?!])|(?<=\n)', text)
    chunks = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if len(part) <= max_chars:
            chunks.append(part)
        else:
            chunks.extend(_hard_split_unicode(part, max_chars))

    # Final invariant: no non-empty chunk should remain substantially over max_chars.
    final = []
    for chunk in chunks:
        if len(chunk) > max_chars + 8:
            final.extend(_hard_split_unicode(chunk, max_chars))
        elif chunk.strip():
            final.append(chunk.strip())
    return final

# ==========================================================
# 4. ULTRA LONG-TEXT GENERATION PIPELINE
# ==========================================================
# Result files are stored as real files and served by Gradio.
# IMPORTANT: do NOT Base64-embed the MP3 into HTML.  Embedding a whole MP3 in
# the event response makes the browser wait for a very large JSON/HTML payload
# before the waveform can read metadata, which is why the player can sit at 0:00.
OUTPUT_DIR = "/content/yf_tts_outputs" if os.path.isdir("/content") else os.path.abspath("yf_tts_outputs")
os.makedirs(OUTPUT_DIR, exist_ok=True)
MAX_CHUNK_RETRIES = 2
MAX_SAVED_JOBS = 6


def cleanup_generated_outputs(keep_recent=MAX_SAVED_JOBS):
    """Keep only the newest completed MP3 jobs to avoid filling Colab storage."""
    try:
        files = [
            os.path.join(OUTPUT_DIR, name)
            for name in os.listdir(OUTPUT_DIR)
            if name.startswith("Long_Voice_") and name.endswith(".mp3")
        ]
        files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
        for old_path in files[max(1, int(keep_recent)):]:
            _safe_remove(old_path)
            _safe_remove(os.path.splitext(old_path)[0] + ".srt")
            _safe_remove(os.path.splitext(old_path)[0] + ".zip")
    except Exception as exc:
        print(f"[OUTPUT CLEANUP WARNING] {type(exc).__name__}: {exc}")


def _safe_remove(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _make_chunk_audio(full_chunk_text, reference_audio, prompt_text, clone_strength, use_prompt_text):
    """Generate one VoxCPM chunk and normalize it to a clean mono float32 array."""
    if use_prompt_text and prompt_text:
        wav = model.generate(
            text=full_chunk_text,
            prompt_wav_path=reference_audio,
            prompt_text=prompt_text,
            reference_wav_path=reference_audio,
            cfg_value=float(clone_strength),
        )
    else:
        wav = model.generate(
            text=full_chunk_text,
            reference_wav_path=reference_audio,
            cfg_value=float(clone_strength),
        )

    wav = np.asarray(wav, dtype=np.float32).squeeze()
    if wav.size == 0:
        raise RuntimeError("VoxCPM returned an empty audio array")
    if wav.ndim != 1:
        wav = wav.reshape(-1)
    if not np.isfinite(wav).all():
        wav = np.nan_to_num(wav, nan=0.0, posinf=0.0, neginf=0.0)
    return wav


def srt_timestamp(samples, sample_rate):
    ms = round(samples * 1000 / sample_rate)
    hours, ms = divmod(ms, 3600000)
    minutes, ms = divmod(ms, 60000)
    seconds, ms = divmod(ms, 1000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def write_srt(path, cues, sample_rate):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for i, (start, end, text) in enumerate(cues, 1):
            f.write(f"{i}\n{srt_timestamp(start, sample_rate)} --> {srt_timestamp(end, sample_rate)}\n{text.strip()}\n\n")


def generate_vip_long(vip_key, device_fingerprint, text, control_instruction, reference_audio,
                      use_reference_transcript, reference_text, clone_strength,
                      progress=gr.Progress()):
    is_valid, auth_msg, total_quota, used_before, remaining_before = verify_vip_license(
        vip_key, device_fingerprint
    )
    hidden_download = gr.update(value=None, visible=False)

    if not is_valid:
        return None, hidden_download, auth_msg, 0, 0, quota_counter_html(text, 0, 0), hidden_download, hidden_download

    if not text or not text.strip() or not reference_audio:
        return (
            None,
            hidden_download,
            "❌ စာသားနှင့် နမူနာအသံဖိုင် ထည့်သွင်းပေးပါ",
            total_quota,
            remaining_before,
            quota_counter_html(text, total_quota, remaining_before),
            hidden_download, hidden_download,
        )

    clean_text = text.strip()
    request_chars = len(clean_text)
    job_id = f"voice-{int(time.time() * 1000)}-{hashlib.sha1(os.urandom(8)).hexdigest()[:10]}"

    # No fixed per-generation limit. Only the VIP key's remaining TOTAL quota matters.
    reserved, reserve_msg, total_quota, used_after_reserve, remaining_after_reserve = reserve_vip_quota(
        vip_key.strip(), device_fingerprint, request_chars
    )
    if not reserved:
        return (
            None,
            hidden_download,
            reserve_msg,
            total_quota,
            remaining_after_reserve,
            quota_counter_html(text, total_quota, remaining_after_reserve),
            hidden_download, hidden_download,
        )

    chunks = split_burmese_text_long(clean_text, max_chars=90) or [clean_text]
    prompt_text = reference_text.strip() if (use_reference_transcript and reference_text and reference_text.strip()) else None

    audio_segments = []
    cues = []
    sample_cursor = 0
    output_mp3_path = output_srt_path = output_zip_path = None
    silence_gap = 0.15
    sample_rate = int(model.tts_model.sample_rate)
    silence_samples = int(sample_rate * silence_gap)
    total = len(chunks)
    start_all = time.time()

    try:
        for idx, chunk in enumerate(chunks):
            # ETA is meaningful after at least one completed chunk.
            elapsed = time.time() - start_all
            if idx > 0:
                avg_per_chunk = elapsed / idx
                rem_sec = max(0, int(avg_per_chunk * (total - idx)))
            else:
                rem_sec = 0
            rem_min = rem_sec // 60

            progress(
                idx / max(total, 1),
                desc=(
                    f"🎙️ စာကြောင်း ({idx + 1}/{total}) ထုတ်လုပ်နေပါသည်... "
                    + (f"(ခန့်မှန်းကျန်: {rem_min} မိနစ် {rem_sec % 60} စက္ကန့်)" if idx > 0 else "")
                ),
            )

            full_chunk_text = f"({control_instruction}){chunk}" if control_instruction else chunk
            chunk_wav = None
            last_error = None
            last_trace = ""

            # A failed chunk must never be silently skipped. Retry it; if every
            # retry fails, abort the whole job and refund this generation quota.
            for attempt in range(1, MAX_CHUNK_RETRIES + 1):
                try:
                    chunk_wav = _make_chunk_audio(
                        full_chunk_text=full_chunk_text,
                        reference_audio=reference_audio,
                        prompt_text=prompt_text,
                        clone_strength=clone_strength,
                        use_prompt_text=(idx == 0),
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    last_trace = traceback.format_exc()
                    print(
                        f"[VOICE GENERATION RETRY] Chunk #{idx + 1} "
                        f"attempt {attempt}/{MAX_CHUNK_RETRIES}: {type(exc).__name__}: {exc}",
                        flush=True,
                    )
                    print(last_trace, flush=True)
                    gc.collect()
                    if torch.cuda.is_available():
                        torch.cuda.empty_cache()
                    if attempt < MAX_CHUNK_RETRIES:
                        time.sleep(0.35)

            if chunk_wav is None:
                raise RuntimeError(
                    f"Chunk #{idx + 1}/{total} failed after {MAX_CHUNK_RETRIES} attempts: "
                    f"{type(last_error).__name__ if last_error else 'UnknownError'}: {last_error}"
                )

            cues.append((sample_cursor, sample_cursor + len(chunk_wav), chunk))
            sample_cursor += len(chunk_wav)
            audio_segments.append(chunk_wav)
            if idx < total - 1 and silence_samples > 0:
                audio_segments.append(np.zeros(silence_samples, dtype=np.float32))
                sample_cursor += silence_samples

            # Avoid frequent cache flushing; it can slow T4 generation a lot.
            if (idx + 1) % 8 == 0:
                gc.collect()
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()

        if not audio_segments:
            raise RuntimeError("No audio segments were generated")

        progress(0.96, desc="🎧 အသံပိုင်းများကို ပေါင်းစည်းနေပါသည်...")
        final_wav = np.concatenate(audio_segments).astype(np.float32, copy=False)
        ts = int(time.time() * 1000)
        temp_wav_path = os.path.join(OUTPUT_DIR, f"temp_{ts}.wav")
        output_mp3_path = os.path.join(OUTPUT_DIR, f"Long_Voice_{ts}.mp3")

        # Export MP3 once.  The MP3 remains a real file; Gradio serves it to both
        # the waveform player and the DownloadButton without a Base64 copy.
        sf.write(temp_wav_path, final_wav, sample_rate)
        try:
            audio_segment = AudioSegment.from_wav(temp_wav_path)
            audio_segment.export(output_mp3_path, format="mp3", bitrate="192k")
        finally:
            _safe_remove(temp_wav_path)

        if not os.path.exists(output_mp3_path) or os.path.getsize(output_mp3_path) <= 0:
            raise RuntimeError("MP3 export failed or produced an empty file")

        output_srt_path = os.path.splitext(output_mp3_path)[0] + ".srt"
        output_zip_path = os.path.splitext(output_mp3_path)[0] + ".zip"
        write_srt(output_srt_path, cues, sample_rate)
        import zipfile
        with zipfile.ZipFile(output_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in (output_mp3_path, output_srt_path):
                archive.write(path, arcname=os.path.basename(path))
        duration_sec = len(final_wav) / sample_rate
        mins = int(duration_sec // 60)
        secs = int(duration_sec % 60)

        _, _, total_final, used_final, remaining_final = verify_vip_license(vip_key, device_fingerprint)
        usage_line = (
            f"📊 **VIP Usage:** **Unlimited ♾️** · Used **{used_final:,}**"
            if total_final == UNLIMITED_QUOTA_SENTINEL
            else f"📊 **VIP Usage:** **{used_final:,} / {total_final:,}** · Remaining **{remaining_final:,}**"
        )

        elapsed_total = int(time.time() - start_all)
        elapsed_min = elapsed_total // 60
        elapsed_sec = elapsed_total % 60
        status_text = (
            f"🎉 {auth_msg}\n\n"
            f"✅ **စာကြောင်းပေါင်း ({total}) ကြောင်း အပြည့်အစုံ အောင်မြင်စွာ ထုတ်လုပ်ပြီးပါပြီ!**\n"
            f"🔤 **ဒီတစ်ကြိမ် အသုံးပြုစာလုံး:** **{request_chars:,}**\n"
            f"{usage_line}\n"
            f"⏱️ **စုစုပေါင်း အသံကြာချိန်:** **{mins} မိနစ် {secs} စက္ကန့်**\n"
            f"⚙️ **Generate + Export အချိန်:** **{elapsed_min} မိနစ် {elapsed_sec} စက္ကန့်**"
        )

        record_voice_usage(vip_key, request_chars, "success", "MP3", time.time() - start_all, "", job_id)
        cleanup_generated_outputs()
        progress(1.0, desc="✅ MP3 + SRT အဆင်သင့်ဖြစ်ပါပြီ")
        return (
            output_mp3_path,
            gr.update(value=output_mp3_path, visible=True),
            status_text,
            total_final,
            remaining_final,
            quota_counter_html("", total_final, remaining_final),
            gr.update(value=output_srt_path, visible=True),
            gr.update(value=output_zip_path, visible=True),
        )

    except Exception as exc:
        for path in (output_mp3_path, output_srt_path, output_zip_path):
            _safe_remove(path)
        # Never charge the user for a generation that does not produce a complete MP3.
        release_vip_quota(vip_key.strip(), request_chars)
        record_voice_usage(vip_key, request_chars, "failed_refunded", "MP3", time.time() - start_all, f"{type(exc).__name__}: {exc}", job_id)
        _, _, total2, used2, remaining2 = verify_vip_license(vip_key, device_fingerprint)
        trace_lines = traceback.format_exc().strip().splitlines()[-12:]
        short_trace = "\n".join(trace_lines)
        error_status = (
            "❌ **အသံထုတ်လုပ်ခြင်း မအောင်မြင်ပါ။**\n\n"
            "စာကြောင်းတစ်ပိုင်းကို ဖြတ်ကျော်ပြီး partial audio မထုတ်ထားပါ။ "
            "ဒီတစ်ကြိမ် အသုံးပြုစာလုံး quota ကို ပြန်ဖြည့်ပေးထားပါသည်။\n\n"
            f"**တကယ့် Error:** `{type(exc).__name__}: {exc}`\n\n"
            f"**Traceback (နောက်ဆုံး 12 လိုင်း):**\n```text\n{short_trace}\n```"
        )
        return (
            None,
            hidden_download,
            error_status,
            total2,
            remaining2,
            quota_counter_html(text, total2, remaining2),
            hidden_download, hidden_download,
        )

# ==========================================================
# 5. YF TTS · LUXURY BLACK & GOLD GRADIO UI
# ==========================================================
APP_CSS = """
body {
    background:
        radial-gradient(circle at 8% 3%, rgba(255, 198, 76, .15), transparent 31%),
        radial-gradient(circle at 92% 10%, rgba(174, 125, 28, .14), transparent 28%),
        linear-gradient(150deg, #070707, #11100c 55%, #090909);
    color: #f8f3e7;
}
.gradio-container {
    max-width: 1180px !important;
    margin: 0 auto !important;
    padding: 28px 18px 44px !important;
}
.hero-card {
    position: relative;
    overflow: hidden;
    padding: 34px 34px 30px;
    border: 1px solid rgba(235, 190, 82, .37);
    border-radius: 24px;
    background: linear-gradient(118deg, rgba(36, 29, 12, .96), rgba(17, 16, 13, .96) 58%, rgba(57, 40, 11, .78));
    box-shadow: 0 22px 60px rgba(0, 0, 0, .42), inset 0 1px 0 rgba(255, 230, 169, .10);
    margin-bottom: 20px;
}
.hero-card::after {
    content: "YF";
    position: absolute;
    right: 30px;
    top: -44px;
    color: rgba(255, 212, 118, .07);
    font-size: 168px;
    font-weight: 800;
    letter-spacing: -16px;
    pointer-events: none;
}
.brand-kicker { color: #e4b650; font-size: 12px; font-weight: 800; letter-spacing: 2px; text-transform: uppercase; }
.hero-card h1 { position: relative; margin: 7px 0 9px; font-size: clamp(28px, 4vw, 43px); color: #fff9e9 !important; }
.hero-card p { position: relative; max-width: 690px; margin: 0; color: #d5cdbc; line-height: 1.75; }
.feature-row { position: relative; display: flex; flex-wrap: wrap; gap: 9px; margin-top: 19px; }
.feature-pill {
    padding: 7px 12px;
    border: 1px solid rgba(238, 195, 90, .27);
    border-radius: 999px;
    background: rgba(242, 190, 66, .08);
    color: #f4d890;
    font-size: 13px;
}
.panel {
    border: 1px solid rgba(231, 191, 97, .17) !important;
    border-radius: 20px !important;
    padding: 20px !important;
    background: linear-gradient(145deg, rgba(30, 29, 25, .92), rgba(16, 16, 15, .94)) !important;
    box-shadow: 0 16px 42px rgba(0, 0, 0, .27);
}
.section-number { color: #e5b44c; font-size: 12px; font-weight: 800; letter-spacing: 1.4px; }
.section-title h3 { margin: 3px 0 2px; color: #fff7e2 !important; font-size: 20px; font-weight: 700; }
.section-title p { margin: 0 0 15px; color: #aaa18f; font-size: 14px; }
#generate-btn, #generate-btn button {
    min-height: 54px;
    border: 1px solid rgba(255, 235, 182, .42) !important;
    border-radius: 13px !important;
    background: linear-gradient(105deg, #bb7b13, #f0c55d 52%, #bb7b13) !important;
    color: #1b1203 !important;
    box-shadow: 0 12px 28px rgba(193, 130, 16, .26);
    font-size: 16px !important;
    font-weight: 800 !important;
}
#generate-btn {
    width: 100%;
}
#generate-btn:hover, #generate-btn button:hover { transform: translateY(-1px); filter: brightness(1.08); }
#download-btn, #download-btn button {
    width:100% !important;
    min-height:48px !important;
    border-radius:12px !important;
    font-weight:800 !important;
}
.char-counter {
    margin: 8px 0 4px;
    padding: 10px 13px;
    border-radius: 10px;
    font-size: 13px;
    line-height: 1.5;
    border: 1px solid rgba(231, 191, 97, .18);
    background: rgba(255,255,255,.035);
}
.char-counter.ok { color: #9ce8b6; border-color: rgba(16,185,129,.32); background: rgba(16,185,129,.08); }
.char-counter.over { color: #ffaaa5; border-color: rgba(239,68,68,.38); background: rgba(239,68,68,.09); }
.char-counter.neutral { color: #d7cba9; }
.footer-note { text-align: center; color: #8f856f; font-size: 12px; margin-top: 18px; }
.wizard-progress { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:7px; max-width:760px; margin:0 auto 17px; }
.wizard-step { min-width:0; display:flex; align-items:center; justify-content:center; gap:7px; padding:9px 6px; border:1px solid rgba(231,191,97,.14); border-radius:12px; color:#8f856f; background:rgba(255,255,255,.02); font-size:12px; font-weight:700; }
.wizard-step.active { color:#ffecb4; border-color:rgba(240,197,93,.65); background:linear-gradient(115deg,rgba(187,123,19,.28),rgba(240,197,93,.10)); box-shadow:0 6px 19px rgba(193,130,16,.16); }
.wizard-step.done { color:#bce9c7; border-color:rgba(88,190,123,.35); }
.wizard-dot { display:grid; place-items:center; flex:0 0 21px; width:21px; height:21px; border-radius:50%; color:#d7cba9; background:rgba(255,255,255,.09); font-size:11px; }
.wizard-step.active .wizard-dot { color:#231503; background:#f0c55d; }
.wizard-step.done .wizard-dot { color:#0d351b; background:#83d9a0; }
.wizard-stage { animation:wizard-in .4s cubic-bezier(.2,.8,.2,1) both; }
@keyframes wizard-in { from { opacity:0; transform:translateY(17px) scale(.985); filter:blur(3px); } to { opacity:1; transform:translateY(0) scale(1); filter:blur(0); } }
.stage-card { max-width:760px; margin:0 auto; }
/* Keep Gradio's waveform controls intact; constrain only the outside player box. */
#reference-audio { width:100% !important; min-width:0 !important; max-width:100% !important; overflow:hidden !important; }
#reference-audio *, #reference-audio .wrap, #reference-audio .audio-container { min-width:0 !important; max-width:100% !important; box-sizing:border-box !important; }
.loading-flow { position:relative; overflow:hidden; margin:6px 0 16px; padding:18px; border:1px solid rgba(240,197,93,.3); border-radius:16px; background:linear-gradient(135deg,rgba(187,123,19,.18),rgba(21,19,13,.75)); }
.loading-flow > div:nth-child(2) { margin-left:62px; min-height:44px; }
.loading-flow b { color:#ffe4a0; font-size:16px; }
.loading-flow p { margin:3px 0 0; color:#c9bfa9; font-size:12px; line-height:1.55; }
.pulse-orb { position:absolute; left:17px; top:20px; width:38px; height:38px; border-radius:50%; background:#e7b547; box-shadow:0 0 0 0 rgba(240,197,93,.55); animation:pulse-orb 1.45s infinite; }
.pulse-orb span { position:absolute; inset:11px; border-radius:50%; background:#271703; }
@keyframes pulse-orb { 70% { box-shadow:0 0 0 13px rgba(240,197,93,0); } 100% { box-shadow:0 0 0 0 rgba(240,197,93,0); } }
.loading-track { height:5px; margin-top:14px; overflow:hidden; border-radius:999px; background:rgba(255,255,255,.10); }
.loading-track i { display:block; width:42%; height:100%; border-radius:inherit; background:linear-gradient(90deg,#b57512,#ffe19a,#b57512); animation:loading-slide 1.3s ease-in-out infinite; }
@keyframes loading-slide { from { transform:translateX(-110%); } to { transform:translateX(320%); } }
.loading-steps { display:flex; justify-content:space-between; gap:6px; margin-top:10px; color:#cdbb8e; font-size:10px; }
.native-audio-result { display:flex; align-items:center; gap:12px; margin:10px 0; padding:14px; border:1px solid rgba(90,220,164,.28); border-radius:14px; background:rgba(57,190,128,.08); color:#e5fff0; font-size:13px; line-height:1.55; }
.native-audio-result span { color:#b5ccb9; font-size:12px; }
.result-icon { display:grid; place-items:center; flex:0 0 32px; width:32px; height:32px; border-radius:50%; background:#72dfa1; color:#09331c; font-weight:900; }
@media (max-width: 700px) {
    html, body { width:100% !important; max-width:100% !important; overflow-x:hidden !important; }
    .gradio-container { width:100% !important; max-width:100vw !important; box-sizing:border-box !important; overflow-x:hidden !important; }
    .gradio-container { padding: 12px 10px 28px !important; }
    .hero-card { padding: 24px 19px; border-radius: 17px; }
    .panel { padding: 13px !important; border-radius: 15px !important; }
    .hero-card::after { right: 15px; font-size: 114px; }
    .hero-card h1 { font-size:23px !important; line-height:1.38 !important; overflow-wrap:anywhere; }
    .hero-card p { font-size:13px; line-height:1.55; overflow-wrap:anywhere; }
    .wizard-progress { gap:4px; margin-bottom:13px; }
    .wizard-step { min-height:56px; flex-direction:column; gap:3px; padding:6px 2px; font-size:10px; }
    .wizard-label { overflow:hidden; max-width:100%; text-overflow:ellipsis; white-space:nowrap; }
    .stage-card { width:100% !important; min-width:0 !important; margin:0; box-sizing:border-box !important; }
    .stage-card > * { min-width:0 !important; }
    #reference-audio { width:100% !important; max-width:320px !important; margin:0 auto !important; }
    #reference-audio canvas, #reference-audio svg { max-width:100% !important; }
    .loading-steps { font-size:9px; }
}

/* Compact, fixed-width waveform players for both upload and generated audio. */
@media (max-width: 700px) {
    .gradio-container, .gradio-container .main, .gradio-container .wrap,
    .gradio-container .form, .gradio-container .block, .gradio-container .column,
    .gradio-container .gr-group, .gradio-container .gr-box {
        min-width:0 !important; max-width:100% !important; box-sizing:border-box !important;
    }
    .gradio-container .prose, .gradio-container .prose *, .gradio-container p,
    .gradio-container span, .gradio-container label, .gradio-container button {
        overflow-wrap:anywhere !important; word-break:break-word !important;
    }
    .hero-card { padding:20px 18px !important; background:linear-gradient(145deg,#151715,#0d1110) !important; }
    .hero-card::after { display:none !important; }
    .brand-kicker { font-size:10px !important; letter-spacing:1.25px !important; }
    .hero-card h1 { font-size:21px !important; line-height:1.42 !important; margin:6px 0 !important; }
    .feature-row { gap:6px !important; margin-top:13px !important; }
    .feature-pill { padding:6px 9px !important; font-size:11px !important; }
    .panel { padding:14px !important; background:#121513 !important; }
    .section-title h3 { font-size:18px !important; line-height:1.4 !important; }
    #reference-audio, #result-audio {
        width:280px !important; min-width:0 !important;
        max-width:calc(100vw - 64px) !important; margin:8px auto !important;
        overflow:hidden !important;
    }
    #reference-audio *, #result-audio *,
    #reference-audio .audio-container, #result-audio .audio-container,
    #reference-audio .wrap, #result-audio .wrap {
        min-width:0 !important; max-width:100% !important; box-sizing:border-box !important;
    }
    #reference-audio canvas, #result-audio canvas,
    #reference-audio svg, #result-audio svg { width:100% !important; max-width:100% !important; }
}

/* Midnight Aurora visual refresh */
body {
    background: radial-gradient(circle at 12% 5%, rgba(88,75,255,.24), transparent 32%),
                radial-gradient(circle at 86% 16%, rgba(20,220,200,.16), transparent 28%),
                linear-gradient(145deg, #08091c, #11113a 50%, #080a19) !important;
}
.hero-card {
    border-color:rgba(130,117,255,.48) !important;
    background:linear-gradient(120deg,rgba(32,28,85,.94),rgba(16,25,62,.96) 60%,rgba(16,69,88,.8)) !important;
    box-shadow:0 22px 55px rgba(15,9,60,.48), inset 0 1px rgba(212,207,255,.16) !important;
}
.hero-card::before { content:""; position:absolute; width:210px; height:210px; top:-110px; right:-65px; border-radius:50%; background:radial-gradient(circle,rgba(51,234,220,.28),transparent 68%); filter:blur(4px); animation:aurora-drift 5s ease-in-out infinite alternate; }
.brand-kicker, .section-number { color:#a79bff !important; }
.hero-card h1, .section-title h3 { color:#f4f1ff !important; }
.feature-pill { border-color:rgba(87,235,222,.30) !important; background:rgba(69,226,213,.09) !important; color:#bffff6 !important; }
.panel { border-color:rgba(126,114,255,.22) !important; background:linear-gradient(145deg,rgba(19,21,52,.96),rgba(12,16,38,.96)) !important; box-shadow:0 16px 42px rgba(4,5,28,.38) !important; }
#generate-btn, #generate-btn button { border-color:rgba(196,190,255,.6) !important; background:linear-gradient(110deg,#6959e8,#9b6df6 48%,#2ecfc7) !important; color:#fff !important; box-shadow:0 12px 28px rgba(102,80,232,.34) !important; }
.wizard-step.active { color:#fff !important; border-color:rgba(141,128,255,.72) !important; background:linear-gradient(115deg,rgba(105,89,232,.42),rgba(46,207,199,.14)) !important; }
.wizard-step.active .wizard-dot { color:#171138 !important; background:#b9afff !important; }
.wizard-step.done { color:#9ff5df !important; border-color:rgba(63,218,176,.38) !important; }
.wizard-step.done .wizard-dot { background:#75e4c4 !important; }
#reference-audio, #result-audio { border:1px solid rgba(74,232,215,.30) !important; border-radius:14px !important; background:rgba(9,15,38,.78) !important; box-shadow:0 9px 22px rgba(7,7,35,.25) !important; }
@keyframes aurora-drift { from { transform:translate3d(-10px,0,0) scale(.92); opacity:.55; } to { transform:translate3d(15px,18px,0) scale(1.14); opacity:1; } }

/* Ocean Glass — final responsive visual system */
.gradio-container { --body-background-fill:#071a24; --body-text-color:#eaf9fb; --block-background-fill:#102b36; --block-label-text-color:#b4d7df; --input-background-fill:#091f2b; --input-border-color:#315665; --input-text-color:#f0fcff; --body-text-color-subdued:#a8c7d0; max-width:1000px !important; color:#eaf9fb; background:transparent !important; }
body { background:radial-gradient(ellipse at 12% 0%,#124d57 0%,transparent 48%),linear-gradient(135deg,#06141e,#0b2532) !important; }
.hero-card { max-width:760px; margin:0 auto 22px; background:linear-gradient(125deg,#123d49,#0b2638 72%) !important; border:1px solid #387783 !important; border-radius:28px; box-shadow:0 20px 60px #0004 !important; }
.hero-card::after { content:"YF"; color:#a4fff012; }
.hero-card::before { display:none; }
.brand-kicker,.section-number { color:#5eead4 !important; letter-spacing:1.6px; }
.hero-card h1,.section-title h3 { color:#effdff !important; }
.hero-card p,.section-title p { color:#b4d0d9 !important; }
.feature-pill { color:#a7f3d0 !important; background:#0d403e !important; border-color:#32746d !important; }
.panel { background:linear-gradient(145deg,#14313c,#0c222e) !important; border:1px solid #315562 !important; box-shadow:0 14px 40px #0003 !important; }
#generate-btn,#generate-btn button { background:linear-gradient(110deg,#087e83,#0d9488) !important; color:white !important; border:1px solid #4ed6c6 !important; box-shadow:0 8px 25px #0d948833 !important; }
.wizard-step { color:#a2bdc7; border-color:#315562; background:#102b36; }
.wizard-step.active { background:#124e50 !important; border-color:#5eead4 !important; color:#eafffa !important; }
.wizard-step.active .wizard-dot { background:#5eead4 !important; color:#073b39 !important; }
.loading-flow { background:#103a42; border-color:#367b80; }
.loading-flow b { color:#a7f3d0; } .loading-flow p,.loading-steps { color:#b4d0d9; }
.pulse-orb { background:#5eead4; } .pulse-orb span { background:#0d4b4b; }
.loading-track i { background:linear-gradient(90deg,#0d9488,#99f6e4,#0d9488); }
.char-counter.neutral { color:#b4d0d9; }
#reference-audio,#result-audio { background:#0a2330 !important; border-color:#367b80 !important; }
.support-card { max-width:760px; margin:18px auto 0; display:flex; align-items:center; justify-content:space-between; gap:16px; padding:18px 20px; border:1px solid #315562; border-radius:18px; background:#102b36; color:#eaf9fb; }
.support-card p { margin:5px 0 0; color:#b4d0d9; font-size:13px; }
.telegram-link { display:inline-flex; align-items:center; justify-content:center; gap:8px; padding:11px 17px; border-radius:12px; background:#087baa; color:white !important; font-weight:700; text-decoration:none !important; position:relative; z-index:1; }
.telegram-link:hover { background:#09658d; } .telegram-link:focus-visible { outline:3px solid #99f6e4; outline-offset:3px; }
.hero-contact { margin-top:16px; position:relative; } .footer-note { color:#a8c7d0; }
@media(max-width:700px) { .support-card { flex-direction:column; align-items:stretch; text-align:center; padding:14px; } .hero-card { border-radius:20px; } .telegram-link { width:100%; box-sizing:border-box; } }

"""

APP_THEME = gr.themes.Soft(
    primary_hue="teal",
    secondary_hue="sky",
    neutral_hue="slate",
)

GET_DEVICE_FINGERPRINT_JS = r"""
(vip, device, ...rest) => {
    // URL-independent browser/device signature for Colab/Gradio share links.
    // This is NOT the phone's biometric fingerprint and does not read IMEI/serial numbers.
    function safe(fn, fallback = "") {
        try {
            const v = fn();
            return (v === undefined || v === null) ? fallback : String(v);
        } catch (e) {
            return fallback;
        }
    }

    function browserFamily() {
        const ua = navigator.userAgent || "";
        if (/SamsungBrowser/i.test(ua)) return "SamsungInternet";
        if (/EdgA|EdgiOS|Edg\//i.test(ua)) return "Edge";
        if (/OPR\//i.test(ua)) return "Opera";
        if (/CriOS|Chrome\//i.test(ua)) return "Chrome";
        if (/FxiOS|Firefox\//i.test(ua)) return "Firefox";
        if (/Safari\//i.test(ua) && !/Chrome|CriOS|Chromium/i.test(ua)) return "Safari";
        return "Other";
    }

    function tinyHash(str) {
        // Compact synchronous non-secret hash. Python applies SHA-256 before DB storage.
        let h1 = 0x811c9dc5;
        let h2 = 0x9e3779b9;
        for (let i = 0; i < str.length; i++) {
            const c = str.charCodeAt(i);
            h1 ^= c;
            h1 = Math.imul(h1, 0x01000193) >>> 0;
            h2 ^= (c + i) >>> 0;
            h2 = Math.imul(h2, 0x85ebca6b) >>> 0;
        }
        return h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0");
    }

    function canvasSignature() {
        try {
            const c = document.createElement("canvas");
            c.width = 280;
            c.height = 60;
            const ctx = c.getContext("2d");
            if (!ctx) return "no-canvas";
            ctx.textBaseline = "top";
            ctx.font = "16px Arial";
            ctx.fillStyle = "#f60";
            ctx.fillRect(4, 4, 120, 24);
            ctx.fillStyle = "#069";
            ctx.fillText("YF-TTS-Device-2026 မြန်မာ", 7, 8);
            ctx.globalCompositeOperation = "multiply";
            ctx.fillStyle = "rgba(120,80,220,.65)";
            ctx.beginPath();
            ctx.arc(180, 27, 18, 0, Math.PI * 2);
            ctx.fill();
            return tinyHash(c.toDataURL());
        } catch (e) {
            return "canvas-blocked";
        }
    }

    function webglSignature() {
        try {
            const c = document.createElement("canvas");
            const gl = c.getContext("webgl") || c.getContext("experimental-webgl");
            if (!gl) return "no-webgl";
            const ext = gl.getExtension("WEBGL_debug_renderer_info");
            const vendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
            const renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
            return tinyHash(String(vendor) + "|" + String(renderer));
        } catch (e) {
            return "webgl-blocked";
        }
    }

    const sw = Number(screen.width || 0);
    const sh = Number(screen.height || 0);
    // Normalize orientation so rotating the phone does not change the signature.
    const screenShort = Math.min(sw, sh);
    const screenLong = Math.max(sw, sh);

    const uaDataPlatform = safe(() => navigator.userAgentData && navigator.userAgentData.platform, "");
    const uaDataMobile = safe(() => navigator.userAgentData && navigator.userAgentData.mobile, "");

    // Keep the old value once so keys bound by v2 can be migrated without reset.
    const legacyParts = [
        "yf-device-fingerprint-v2",
        uaDataPlatform || safe(() => navigator.platform, "unknown"),
        uaDataMobile || (/Mobi|Android|iPhone|iPad/i.test(navigator.userAgent || "") ? "mobile" : "desktop"),
        browserFamily(),
        `${screenShort}x${screenLong}`,
        safe(() => screen.colorDepth, "0"),
        safe(() => navigator.hardwareConcurrency, "0"),
        safe(() => navigator.deviceMemory, "0"),
        safe(() => navigator.maxTouchPoints, "0"),
        canvasSignature(),
        webglSignature(),
    ];

    // v4: stronger browser/device signature. It remains URL-independent so a
    // temporary Cloudflare/Gradio link change does not automatically release the key.
    // Browser APIs cannot expose IMEI/serial numbers, so this is a browser fingerprint,
    // not a guaranteed physical-hardware identifier.
    const v3StableParts = [
        "yf-device-fingerprint-v3-stable",
        uaDataPlatform || safe(() => navigator.platform, "unknown"),
        uaDataMobile || (/Mobi|Android|iPhone|iPad/i.test(navigator.userAgent || "") ? "mobile" : "desktop"),
        browserFamily(),
        `${screenShort}x${screenLong}`,
        safe(() => navigator.maxTouchPoints, "0"),
        safe(() => navigator.language, ""),
    ];
    const stableParts = [
        "yf-device-fingerprint-v4",
        uaDataPlatform || safe(() => navigator.platform, "unknown"),
        uaDataMobile || (/Mobi|Android|iPhone|iPad/i.test(navigator.userAgent || "") ? "mobile" : "desktop"),
        browserFamily(),
        `${screenShort}x${screenLong}`,
        safe(() => screen.colorDepth, "0"),
        safe(() => window.devicePixelRatio, "1"),
        safe(() => navigator.hardwareConcurrency, "0"),
        safe(() => navigator.deviceMemory, "0"),
        safe(() => navigator.maxTouchPoints, "0"),
        safe(() => navigator.language, ""),
        safe(() => (navigator.languages || []).join(","), ""),
        safe(() => Intl.DateTimeFormat().resolvedOptions().timeZone, ""),
        canvasSignature(),
        webglSignature(),
    ];
    const fingerprint = JSON.stringify({
        version: 4,
        primary: stableParts.join("|"),
        legacy: [v3StableParts.join("|"), legacyParts.join("|")],
    });
    return [vip, fingerprint, ...rest];
}
"""

with gr.Blocks(title="YF TTS · Burmese AI Voice Studio", theme=APP_THEME, css=APP_CSS) as demo:
    vip_total_quota = gr.State(0)
    vip_remaining_quota = gr.State(0)
    device_fingerprint = gr.Textbox(value="", visible=False, label="Device Fingerprint")
    gr.HTML("""
    <section class="hero-card">
        <div class="brand-kicker">YF TTS · Burmese AI Voice Studio</div>
        <h1>🎙️ သင့်အသံဖြင့် စာသားတိုင်းကို အသက်သွင်းပါ</h1>
        <p>စာမျက်နှာရှည် ဇာတ်ညွှန်းများနှင့် စာအုပ်များကို သင့်နမူနာအသံဖြင့်
        MP3 အသံဖိုင်အဖြစ် ထုတ်လုပ်ပါ။</p>
        <div class="feature-row">
            <span class="feature-pill">🎙️ Voice Studio</span>
            <span class="feature-pill">📥 MP3 Download</span>
            <span class="feature-pill">👑 VIP</span>
        </div>
        <div class="hero-contact"><a class="telegram-link" href="https://t.me/yufei199" target="_blank" rel="noopener noreferrer">✈ Telegram · @yufei199</a></div>
    </section>
    """)

    wizard_progress = gr.HTML(wizard_progress_html(1))

    with gr.Column(visible=True, elem_classes=["wizard-stage", "stage-card", "panel"]) as vip_step:
        gr.HTML("""
        <div class="section-title"><div class="section-number">STEP 01 · VIP ACCESS</div>
        <h3>VIP Key ကို အတည်ပြုပါ</h3><p>သင့် License Key ကို စစ်ဆေးပြီး quota ကို ရယူပါ။</p></div>
        """)
        vip_key = gr.Textbox(label="🔑 VIP License Key", placeholder="VIP-USER01-20260430-XXXXXXXX", type="password")
        verify_vip_btn = gr.Button("Continue → VIP Key Verify", variant="primary", elem_id="generate-btn")
        vip_verify_status = gr.Markdown("VIP Key ကို Verify လုပ်ပြီး နောက်အဆင့်သို့ ဆက်သွားပါ။")

    with gr.Column(visible=False, elem_classes=["wizard-stage", "stage-card", "panel"]) as text_step:
        gr.HTML("""
        <div class="section-title"><div class="section-number">STEP 02 · SCRIPT</div>
        <h3>ဖတ်စေလိုသော စာသားထည့်ပါ</h3><p>ဇာတ်ညွှန်း သို့မဟုတ် စာပိုဒ်ကို ထည့်ပြီး နောက်တစ်ဆင့်သို့ ဆက်ပါ။</p></div>
        """)
        text_in = gr.Textbox(label="📝 ဖတ်စေလိုသော စာသား", lines=13, placeholder="ဇာတ်ညွှန်း သို့မဟုတ် စာပိုဒ်အရှည်ကို ဤနေရာတွင် ကူးထည့်ပါ...")
        char_counter = gr.HTML(quota_counter_html("", 0, 0))
        text_continue_btn = gr.Button("Continue → နမူနာအသံ ထည့်မည်", variant="primary", elem_id="generate-btn")
        text_step_status = gr.Markdown("")

    with gr.Column(visible=False, elem_classes=["wizard-stage", "stage-card", "panel"]) as voice_step:
        gr.HTML("""
        <div class="section-title"><div class="section-number">STEP 03 · VOICE SAMPLE</div>
        <h3>နမူနာအသံ ထည့်ပါ</h3><p>5–15 seconds ရှိသော အသံနမူနာကောင်းတစ်ခုကို တင်ပါ။</p></div>
        """)
        audio_in = gr.Audio(type="filepath", sources=["upload"], label="🎤 နမူနာအသံ (5–15 seconds)", elem_id="reference-audio")
        with gr.Accordion("⚙️ Advanced Voice Settings", open=False):
            control_in = gr.Textbox(label="အသံပုံစံညွှန်ကြားချက် (Optional)", placeholder="ဥပမာ — cheerful, calm, whisper, fast")
            clone_str = gr.Slider(minimum=1.0, maximum=3.0, value=2.8, step=0.1, label="Clone Strength")
            use_transcript = gr.Checkbox(label="နမူနာအသံ၏ မူရင်းစာသားကို အသုံးပြုမည်", value=False)
            ref_text_in = gr.Textbox(label="နမူနာအသံ၏ မူရင်းစာသား (Optional)", lines=2)
        gen_btn = gr.Button("✨ MP3 + SRT စတင်ထုတ်လုပ်မည်", variant="primary", elem_id="generate-btn")

    with gr.Column(visible=False, elem_classes=["wizard-stage", "stage-card", "panel"]) as result_step:
        gr.HTML("""
        <div class="section-title"><div class="section-number">STEP 04 · RESULT</div>
        <h3>သင့်အသံဖိုင်ကို ပြင်ဆင်နေပါသည်</h3><p>ပြီးသွားလျှင် MP3 နှင့် SRT စာတန်းထိုးဖိုင်ကို download လုပ်နိုင်ပါသည်။</p></div>
        """)
        loading_flow = gr.HTML(visible=False)
        status_markdown = gr.Markdown("⏳ အသံထုတ်လုပ်မှုကို စတင်နေပါသည်…")
        audio_preview = gr.Audio(
            type="filepath",
            format="mp3",
            autoplay=False,
            buttons=["download"],
            label="🎧 ထုတ်လုပ်ပြီးသောအသံ",
            elem_id="result-audio",
        )
        download_button = gr.DownloadButton(
            "📥 MP3 အသံဖိုင် တိုက်ရိုက်ဒေါင်းလုဒ် (.mp3)",
            value=None,
            visible=False,
            variant="primary",
            elem_id="download-btn",
        )
        srt_download = gr.DownloadButton("📝 Download SRT Subtitle (.srt)", value=None, visible=False, variant="secondary")
        zip_download = gr.DownloadButton("📦 Download MP3 + SRT (.zip)", value=None, visible=False, variant="secondary")
        another_btn = gr.Button("➕ နောက်ထပ်အသံတစ်ပုဒ် ထုတ်မည်", variant="primary", elem_id="generate-btn")

    gr.HTML("""
    <aside class="support-card">
      <div><strong>💬 Customer Support · ဆက်သွယ်ရန်</strong>
      <p>VIP Key ဝယ်ယူရန်၊ Device Reset နှင့် အသုံးပြုမှု အကူအညီများအတွက် ဆက်သွယ်နိုင်ပါသည်။</p></div>
      <a class="telegram-link" href="https://t.me/yufei199" target="_blank" rel="noopener noreferrer">✈ @yufei199</a>
    </aside>
    <div class="footer-note">YF TTS · Burmese AI Voice Studio · VIP Access</div>
    """)

    verify_vip_btn.click(
        fn=verify_and_open_text_step,
        inputs=[vip_key, device_fingerprint, text_in],
        outputs=[vip_verify_status, vip_total_quota, vip_remaining_quota, char_counter, vip_step, text_step, wizard_progress],
        js=GET_DEVICE_FINGERPRINT_JS,
    )

    vip_key.submit(
        fn=verify_and_open_text_step,
        inputs=[vip_key, device_fingerprint, text_in],
        outputs=[vip_verify_status, vip_total_quota, vip_remaining_quota, char_counter, vip_step, text_step, wizard_progress],
        js=GET_DEVICE_FINGERPRINT_JS,
    )

    text_in.input(
        fn=update_quota_counter,
        inputs=[text_in, vip_total_quota, vip_remaining_quota],
        outputs=[char_counter],
    )

    text_continue_btn.click(
        fn=open_voice_step,
        inputs=[text_in],
        outputs=[text_step_status, text_step, voice_step, wizard_progress],
    )

    generation_event = gen_btn.click(
        fn=open_result_step,
        outputs=[voice_step, result_step, wizard_progress, loading_flow, status_markdown, another_btn],
    )
    generation_done = generation_event.then(
        fn=generate_vip_long,
        inputs=[vip_key, device_fingerprint, text_in, control_in, audio_in, use_transcript, ref_text_in, clone_str],
        outputs=[audio_preview, download_button, status_markdown, vip_total_quota, vip_remaining_quota, char_counter, srt_download, zip_download],
        js=GET_DEVICE_FINGERPRINT_JS,
    )
    generation_done.then(fn=finish_generation_ui, outputs=[loading_flow, another_btn])

    another_btn.click(
        fn=start_another_generation,
        inputs=[vip_total_quota, vip_remaining_quota],
        outputs=[
            result_step, text_step, voice_step, wizard_progress,
            text_in, char_counter, text_step_status,
            audio_preview, download_button, status_markdown,
            loading_flow, audio_in, srt_download, zip_download,
        ],
    )

# ==========================================================
# 6. GOOGLE COLAB + CLOUDFLARE QUICK TUNNEL LAUNCHER (FIXED)
# ==========================================================
# Gradio runs only on localhost. cloudflared exposes that local port as
# https://xxxx.trycloudflare.com. No gradio.live share tunnel is used.
import socket
import platform
import urllib.request
from pathlib import Path


def _find_free_port():
    """Ask the OS for an unused localhost TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_local_server(port, timeout=45):
    """Wait until the local Gradio server is accepting TCP connections."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=1):
                return True
        except OSError:
            time.sleep(0.25)
    return False


def _cloudflared_download_url():
    machine = platform.machine().lower()
    if machine in {"x86_64", "amd64"}:
        arch = "amd64"
    elif machine in {"aarch64", "arm64"}:
        arch = "arm64"
    else:
        raise RuntimeError(f"Unsupported Colab CPU architecture: {machine}")
    return f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"


def _cloudflared_works(binary_path):
    try:
        p = subprocess.run(
            [binary_path, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=10,
        )
        return p.returncode == 0 and "cloudflared" in (p.stdout or "").lower()
    except Exception:
        return False


def _ensure_cloudflared():
    """Download the official cloudflared binary once per Colab runtime."""
    binary_path = "/content/cloudflared"

    if os.path.exists(binary_path) and os.access(binary_path, os.X_OK):
        if _cloudflared_works(binary_path):
            print("☁️ cloudflared ရှိပြီးသားဖြစ်ပါသည်။")
            return binary_path
        try:
            os.remove(binary_path)
        except OSError:
            pass

    print("☁️ Cloudflare Tunnel binary ကို download လုပ်နေပါသည်...")
    url = _cloudflared_download_url()
    try:
        urllib.request.urlretrieve(url, binary_path)
        os.chmod(binary_path, 0o755)
    except Exception as exc:
        raise RuntimeError(f"cloudflared download မအောင်မြင်ပါ: {exc}") from exc

    if not _cloudflared_works(binary_path):
        raise RuntimeError("cloudflared binary ကို run မရပါ။ Colab Runtime ကို Restart ပြီး ထပ် Run ပါ။")

    print("✅ cloudflared အဆင်သင့်ဖြစ်ပါပြီ။")
    return binary_path


def _stop_previous_colab_servers():
    """Best-effort cleanup when the same Colab cell is run again."""
    old_cf = globals().get("_YF_CLOUDFLARED_PROCESS")
    if old_cf is not None:
        try:
            if old_cf.poll() is None:
                old_cf.terminate()
                try:
                    old_cf.wait(timeout=3)
                except Exception:
                    old_cf.kill()
        except Exception:
            pass

    old_log_handle = globals().get("_YF_CLOUDFLARED_LOG_HANDLE")
    if old_log_handle is not None:
        try:
            old_log_handle.close()
        except Exception:
            pass

    old_demo = globals().get("_YF_RUNNING_DEMO")
    if old_demo is not None:
        try:
            old_demo.close()
        except Exception:
            pass


def _read_log_text(log_path):
    try:
        return Path(log_path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def _start_cloudflare_process(cloudflared, port, protocol="http2", attempt=1):
    """Start cloudflared without blocking on stdout.readline()."""
    global _YF_CLOUDFLARED_PROCESS, _YF_CLOUDFLARED_LOG_HANDLE

    log_path = f"/content/yf_cloudflared_{attempt}.log"
    try:
        os.remove(log_path)
    except OSError:
        pass

    cmd = [
        cloudflared,
        "tunnel",
        "--url", f"http://localhost:{port}",
        "--no-autoupdate",
        "--loglevel", "info",
    ]
    if protocol:
        cmd += ["--protocol", protocol]

    _YF_CLOUDFLARED_LOG_HANDLE = open(log_path, "w", encoding="utf-8")
    _YF_CLOUDFLARED_PROCESS = subprocess.Popen(
        cmd,
        stdout=_YF_CLOUDFLARED_LOG_HANDLE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return _YF_CLOUDFLARED_PROCESS, log_path


def _wait_for_cloudflare_url(proc, log_path, timeout=60):
    """Poll the cloudflared log file so timeout always works."""
    pattern = re.compile(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com")
    deadline = time.time() + timeout
    last_text = ""

    while time.time() < deadline:
        last_text = _read_log_text(log_path)
        match = pattern.search(last_text)
        if match:
            return match.group(0), last_text

        if proc.poll() is not None:
            # Process exited; one final read before giving up.
            time.sleep(0.25)
            last_text = _read_log_text(log_path)
            match = pattern.search(last_text)
            if match:
                return match.group(0), last_text
            break

        time.sleep(0.4)

    return None, last_text


def _terminate_process(proc):
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
    except Exception:
        pass


def launch_with_cloudflare(gradio_app):
    """
    Colab-safe launcher:
      1) prepare cloudflared first
      2) launch Gradio locally and create a Gradio share link
      3) open a TryCloudflare Quick Tunnel
      4) print both public links
    """
    global _YF_CLOUDFLARED_PROCESS, _YF_RUNNING_DEMO

    _stop_previous_colab_servers()
    cloudflared = _ensure_cloudflared()
    port = _find_free_port()

    print(f"🚀 Gradio local server စတင်နေပါသည်... http://127.0.0.1:{port}")
    launch_result = gradio_app.queue().launch(
        server_name="127.0.0.1",
        server_port=port,
        share=True,
        debug=False,
        prevent_thread_lock=True,
        show_error=True,
        quiet=True,
        inline=False,       # IMPORTANT in Colab: do not stop here rendering localhost iframe
    )
    _YF_RUNNING_DEMO = gradio_app
    # Gradio versions return different launch tuple shapes, so read the public URL safely.
    gradio_share_url = getattr(gradio_app, "share_url", None)
    if not gradio_share_url and isinstance(launch_result, tuple):
        gradio_share_url = next((item for item in launch_result if isinstance(item, str) and ".gradio.live" in item), None)

    if not _wait_for_local_server(port, timeout=45):
        raise RuntimeError("Gradio local server မစတင်နိုင်ပါ။ Colab output ထဲက error ကို စစ်ပါ။")

    print("✅ Gradio localhost အဆင်သင့်ဖြစ်ပါပြီ။")
    print("☁️ Cloudflare Quick Tunnel စတင်နေပါသည်...")

    # Attempt 1: HTTP/2 is usually reliable in Colab networks where UDP/QUIC may be restricted.
    proc, log_path = _start_cloudflare_process(cloudflared, port, protocol="http2", attempt=1)
    public_url, logs = _wait_for_cloudflare_url(proc, log_path, timeout=60)

    # Attempt 2: let cloudflared choose protocol automatically.
    if not public_url:
        print("⚠️ Cloudflare HTTP/2 attempt မအောင်မြင်သေးပါ။ Auto protocol နဲ့ တစ်ကြိမ် ပြန်ကြိုးစားနေပါသည်...")
        _terminate_process(proc)
        try:
            globals().get("_YF_CLOUDFLARED_LOG_HANDLE").close()
        except Exception:
            pass
        proc, log_path = _start_cloudflare_process(cloudflared, port, protocol=None, attempt=2)
        public_url, logs = _wait_for_cloudflare_url(proc, log_path, timeout=60)

    if not public_url:
        _terminate_process(proc)
        tail_lines = (logs or "").splitlines()[-20:]
        tail = "\n".join(tail_lines)
        raise RuntimeError(
            "Cloudflare public link မထွက်လာပါ။ Runtime > Restart session လုပ်ပြီး cell ကို ပြန် Run ကြည့်ပါ။"
            + (f"\n\nနောက်ဆုံး Cloudflare log:\n{tail}" if tail else "")
        )

    print("\n" + "=" * 76)
    print("✅ YF TTS — PUBLIC LINKS READY")
    print(f"🌐 CLOUDFARE LIVE LINK: {public_url}")
    print(f"🔗 GRADIO SHARE LINK: {gradio_share_url or 'မထွက်သေးပါ — Cloudflare link ကို အသုံးပြုပါ'}")
    print("📌 Link နှစ်ခုလုံးသည် တူညီသော app/runtime ကိုဖွင့်ပေးပါသည်။")
    print("⚠️ Colab runtime ပိတ်သွားရင် link ပိတ်ပြီး ပြန် Run တဲ့အခါ link အသစ်ထွက်ပါမယ်။")
    print("=" * 76 + "\n")

    try:
        from IPython.display import HTML, Markdown, display

        # A real anchor-button is more reliable than relying on Colab's auto-linked console text.
        safe_url = str(public_url).replace('"', '&quot;')
        safe_share_url = str(gradio_share_url or "").replace('"', '&quot;')
        gradio_card = "" if not gradio_share_url else f"""
          <a href="{safe_share_url}" target="_blank" rel="noopener noreferrer"
             style="display:inline-block;background:#7c3aed;color:#fff;padding:14px 22px;
                    border-radius:10px;font-size:17px;font-weight:800;text-decoration:none;
                    margin:0 0 14px 8px;cursor:pointer;pointer-events:auto">
             🔗 OPEN GRADIO SHARE LINK
          </a>"""
        display(HTML(f"""
        <div style="padding:20px;border:2px solid #f0b429;border-radius:14px;
                    background:#111827;color:white;margin:12px 0;font-family:Arial,sans-serif">
          <div style="font-size:13px;opacity:.85;margin-bottom:12px">☁️ CLOUDFLARE LIVE WEBSITE</div>
          <a href="{safe_url}" target="_blank" rel="noopener noreferrer"
             style="display:inline-block;background:#2563eb;color:#fff;padding:14px 22px;
                    border-radius:10px;font-size:17px;font-weight:800;text-decoration:none;
                    margin-bottom:14px;cursor:pointer;pointer-events:auto">
             🌐 OPEN CLOUDFLARE WEBSITE
          </a>
          {gradio_card}
          <div style="margin-top:4px;font-size:13px;opacity:.8">Button မနှိပ်ရပါက အောက်က URL ကို Copy → Browser Address Bar မှာ Paste လုပ်ပါ။</div>
          <div style="margin-top:8px;padding:10px;background:#0b1220;border-radius:8px;
                      word-break:break-all;user-select:text;color:#93c5fd">{safe_url}</div>
        </div>
        """))

        # Markdown link provides a second, independent clickable surface in Colab.
        display(Markdown(
            f"### 🌐 [OPEN CLOUDFLARE LIVE WEBSITE]({public_url})" +
            (f"  |  🔗 [OPEN GRADIO SHARE LINK]({gradio_share_url})" if gradio_share_url else "")
        ))
    except Exception as e:
        print(f"Cloudflare link card display warning: {e}")

    return public_url, gradio_share_url


CLOUDFLARE_PUBLIC_URL, GRADIO_SHARE_URL = launch_with_cloudflare(demo)
