import asyncio
import base64
import hashlib
import json
import os
import re
import socket
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

# Force IPv4 resolution inside listener.py to avoid 130s TCP SYN-SENT hangs on unrouted ISP IPv6
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_only_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    if family == socket.AF_INET6:
        raise socket.gaierror(socket.EAI_ADDRFAMILY, "IPv6 disabled for Whisker/WebPush client")
    target_family = socket.AF_INET if family in (0, socket.AF_UNSPEC) else family
    return [r for r in _orig_getaddrinfo(host, port, target_family, type, proto, flags) if r[0] == socket.AF_INET]


socket.getaddrinfo = _ipv4_only_getaddrinfo

from aiohttp import ClientSession, ClientTimeout, web
from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from pylitterbot import Account
try:
    from pylitterbot import LitterRobot4
    from pylitterbot.robot.litterrobot4 import LITTER_ROBOT_4_MODEL, LR4_ENDPOINT
except ImportError:
    LitterRobot4 = None
    LITTER_ROBOT_4_MODEL = None
    LR4_ENDPOINT = "https://lr4.iothings.site/graphql"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(BASE_DIR, "config.json")
STATE_FILE = os.path.join(BASE_DIR, "state.json")
SUBS_FILE = os.path.join(BASE_DIR, "subscriptions.json")
VAPID_PEM_FILE = os.path.join(BASE_DIR, "vapid_private.pem")
VAPID_META_FILE = os.path.join(BASE_DIR, "vapid_keys.json")

LOOPBACK_HOST = "127.0.0.1"
LOOPBACK_PORT = 3005
EXPRESS_SYNC_URL = "http://127.0.0.1:3000/internal/litter-sync"

MAX_STORED_VISITS = 300
MAX_PUBLIC_VISITS = 80
MIN_CAT_WEIGHT_LBS = 2.5
MAX_CAT_WEIGHT_LBS = 30.0
DEFAULT_WEIGHT_TOLERANCE_LBS = 2.5

WEIGHT_REGEX = re.compile(r"(\d+(?:\.\d+)?)\s*(?:lbs?|pounds?)", re.IGNORECASE)
KG_REGEX = re.compile(r"(\d+(?:\.\d+)?)\s*kg\b", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_ts(ts_str: str) -> float:
    if not ts_str:
        return 0.0
    try:
        cleaned = ts_str.replace("Z", "+00:00")
        return datetime.fromisoformat(cleaned).timestamp()
    except Exception:
        return 0.0


def atomic_write_json(filepath: str, data) -> None:
    tmp_path = f"{filepath}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp_path, filepath)


def load_json_file(filepath: str, default):
    if not os.path.exists(filepath):
        return default
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as err:
        print(f"[Litter] Warning reading {filepath}: {err}")
        return default


def hash_endpoint(endpoint: str) -> str:
    return hashlib.sha256((endpoint or "").encode("utf-8")).hexdigest()[:12]


def ensure_vapid_keys() -> str:
    meta = load_json_file(VAPID_META_FILE, {})
    if os.path.exists(VAPID_PEM_FILE) and meta.get("publicKey"):
        return meta["publicKey"]

    print("[VAPID] Generating persistent ECDSA P-256 VAPID keypair...")
    vapid = Vapid()
    vapid.generate_keys()
    vapid.save_key(VAPID_PEM_FILE)
    try:
        os.chmod(VAPID_PEM_FILE, 0o600)
    except Exception:
        pass

    pub_bytes = vapid.public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_key = base64.urlsafe_b64encode(pub_bytes).rstrip(b"=").decode("ascii")
    atomic_write_json(VAPID_META_FILE, {"publicKey": public_key, "createdAt": utc_now_iso()})
    print(f"[VAPID] Public key ready ({public_key[:16]}...)")
    return public_key


def load_runtime_config() -> dict:
    cfg = load_json_file(CONFIG_FILE, {})
    if not isinstance(cfg, dict):
        return {}
    return cfg


def has_valid_credentials(cfg: dict) -> bool:
    email = str(cfg.get("WHISKER_EMAIL", "")).strip()
    password = str(cfg.get("WHISKER_PASSWORD", "")).strip()
    if not email or not password:
        return False
    if email in ("YOUR_WHISKER_EMAIL", "YOUR_EMAIL") or password in ("YOUR_WHISKER_PASSWORD", "YOUR_PASSWORD"):
        return False
    return True


def normalize_enum_str(val) -> str:
    if val is None:
        return ""
    if hasattr(val, "name"):
        return str(val.name).upper()
    if hasattr(val, "value"):
        return str(val.value).upper()
    return str(val).strip().upper()


def humanize_code(val: str) -> str:
    if not val:
        return "Unknown"
    friendly_map = {
        "RDY": "Ready",
        "READY": "Ready",
        "CCP": "Clean Cycle In Progress",
        "CLEAN_CYCLE": "Clean Cycle In Progress",
        "CCC": "Clean Cycle Complete",
        "CLEAN_CYCLE_COMPLETE": "Clean Cycle Complete",
        "CST": "Cat Sensor Timing",
        "CAT_SENSOR_TIMING": "Cat Sensor Timing",
        "CD": "Cat Detected",
        "CAT_DETECTED": "Cat Detected",
        "CSI": "Cat Sensor Interrupted",
        "CAT_SENSOR_INTERRUPTED": "Cat Sensor Interrupted",
        "CSF": "Cat Sensor Fault",
        "CAT_SENSOR_FAULT": "Cat Sensor Fault",
        "DF1": "Drawer Almost Full (1 Cycle Left)",
        "DF2": "Drawer Almost Full",
        "DFS": "Waste Drawer Full",
        "WASTE_DRAWER_FULL": "Waste Drawer Full",
        "BR": "Bonnet Removed",
        "BONNET_REMOVED": "Bonnet Removed",
        "PD": "Pinch Detect Fault",
        "SPF": "Pinch Detect Fault",
        "PINCH_DETECT": "Pinch Detect Fault",
        "OTF": "Over-Torque Motor Fault",
        "OVER_TORQUE_FAULT": "Over-Torque Motor Fault",
        "DPF": "Dump Position Fault",
        "DUMP_POSITION_FAULT": "Dump Position Fault",
        "HPF": "Home Position Fault",
        "HOME_POSITION_FAULT": "Home Position Fault",
        "OFF": "Powered Off",
        "POWER_OFF": "Powered Off",
        "OFFLINE": "Offline",
        "SLP": "Sleep Mode",
        "SLEEP_MODE": "Sleep Mode",
        "EC": "Empty Cycle",
        "EMPTY_CYCLE": "Empty Cycle",
    }
    upper = val.strip().upper()
    if upper in friendly_map:
        return friendly_map[upper]
    return val.replace("_", " ").title()


def match_cat_by_weight(weight_lbs: float, cats: list) -> str:
    if not cats:
        return "Cat"

    valid_cats = []
    for c in cats:
        try:
            w = float(c.get("weightLbs", 0))
            name = str(c.get("name", "")).strip()
            if name and w > 0:
                valid_cats.append((name, w))
        except (TypeError, ValueError):
            continue

    if not valid_cats:
        return cats[0].get("name", "Cat") if len(cats) == 1 else "Cat"

    valid_cats.sort(key=lambda item: abs(item[1] - weight_lbs))
    best_name, best_w = valid_cats[0]
    if abs(best_w - weight_lbs) <= DEFAULT_WEIGHT_TOLERANCE_LBS:
        return best_name

    # If only one cat is configured and reasonably close, still attribute within 3.5 lbs
    if len(valid_cats) == 1 and abs(best_w - weight_lbs) <= 3.5:
        return best_name

    return "Unmatched"


class LitterMonitorService:
    def __init__(self):
        self.vapid_public_key = ensure_vapid_keys()
        self.config = load_runtime_config()
        self.persisted = load_json_file(
            STATE_FILE,
            {
                "visits": [],
                "customCats": [],
                "cloudPets": [],
                "alertTracker": {},
                "lastAlertLog": [],
                "robotSnapshot": {},
            },
        )
        self.subscriptions = load_json_file(SUBS_FILE, [])
        if not isinstance(self.subscriptions, list):
            self.subscriptions = []

        # Seed customCats from config.json if none saved yet
        if not self.persisted.get("customCats") and isinstance(self.config.get("CATS"), list):
            seeded = []
            for item in self.config["CATS"]:
                if isinstance(item, dict) and item.get("name"):
                    name_str = str(item["name"]).strip()
                    if name_str != "Cat 1":
                        try:
                            seeded.append({"name": name_str, "weightLbs": round(float(item.get("weightLbs", 0)), 2)})
                        except (TypeError, ValueError):
                            pass
            if seeded:
                self.persisted["customCats"] = seeded

        self.account = None
        self.robot = None
        self.connected = False
        self.last_error = None
        self.last_history_fetch = 0.0
        self.last_pet_weight_seen = None
        self.last_status_code = None
        self.sync_lock = asyncio.Lock()
        self.http_session = None

    def get_active_cats(self) -> list:
        custom = self.persisted.get("customCats") or []
        if custom:
            return custom
        return self.persisted.get("cloudPets") or []

    def rematch_auto_visits(self) -> None:
        cats = self.get_active_cats()
        for v in self.persisted.get("visits", []):
            if v.get("autoMatched", True):
                try:
                    v["catName"] = match_cat_by_weight(float(v["weightLbs"]), cats)
                except (KeyError, TypeError, ValueError):
                    pass

    def save_persisted(self) -> None:
        self.persisted["visits"] = (self.persisted.get("visits") or [])[:MAX_STORED_VISITS]
        self.persisted["lastAlertLog"] = (self.persisted.get("lastAlertLog") or [])[:25]
        atomic_write_json(STATE_FILE, self.persisted)

    def save_subscriptions(self) -> None:
        atomic_write_json(SUBS_FILE, self.subscriptions)

    def extract_robot_snapshot(self, robot) -> dict:
        raw = getattr(robot, "_data", {}) or {}
        is_online = bool(getattr(robot, "is_online", raw.get("isOnline", True)))

        status_obj = getattr(robot, "status", None)
        status_code = normalize_enum_str(getattr(robot, "status_code", None) or status_obj or raw.get("robotStatus"))
        status_text = getattr(robot, "status_text", None) or humanize_code(status_code)
        if not is_online:
            status_text = "Offline"

        drawer_level = getattr(robot, "waste_drawer_level", None)
        if drawer_level is None:
            drawer_level = raw.get("dfiLevelPercent")
        try:
            drawer_level = int(round(float(drawer_level))) if drawer_level is not None else None
        except (TypeError, ValueError):
            drawer_level = None

        is_drawer_full = bool(getattr(robot, "is_waste_drawer_full", False) or raw.get("isDFIFull", False))
        if status_code in ("DFS", "WASTE_DRAWER_FULL"):
            is_drawer_full = True

        litter_level = getattr(robot, "litter_level", None)
        if litter_level is None:
            litter_level = raw.get("litterLevelPercent", raw.get("litterLevel"))
        try:
            litter_level = int(round(float(litter_level))) if litter_level is not None else None
        except (TypeError, ValueError):
            litter_level = None

        litter_state = normalize_enum_str(
            getattr(robot, "litter_level_state", None)
            or raw.get("litterLevelState")
            or raw.get("globeLitterLevelIndicator")
        )

        # Hopper inspection across both pylitterbot attributes and raw GraphQL fields
        hopper_status_raw = (
            getattr(robot, "hopper_status", None)
            or raw.get("hopperStatus")
            or raw.get("litterHopperStatus")
        )
        hopper_status = normalize_enum_str(hopper_status_raw)
        hopper_fault = normalize_enum_str(getattr(robot, "hopper_fault", None) or raw.get("hopperFault"))
        is_hopper_disabled = raw.get("isHopperDisabled")
        hopper_enabled = None
        if hasattr(robot, "is_hopper_enabled"):
            hopper_enabled = bool(getattr(robot, "is_hopper_enabled"))
        elif is_hopper_disabled is not None:
            hopper_enabled = not bool(is_hopper_disabled)
        elif hopper_status:
            hopper_enabled = "DISABLED" not in hopper_status

        pet_weight = getattr(robot, "pet_weight", None)
        if pet_weight is None:
            pet_weight = raw.get("catWeight")
        try:
            pet_weight = round(float(pet_weight), 2) if pet_weight is not None else None
        except (TypeError, ValueError):
            pet_weight = None

        cycle_count = getattr(robot, "cycle_count", raw.get("odometerCleanCycles"))
        try:
            cycle_count = int(cycle_count) if cycle_count is not None else None
        except (TypeError, ValueError):
            cycle_count = None

        return {
            "name": getattr(robot, "name", None) or raw.get("nickname") or "Litter-Robot 4",
            "serial": getattr(robot, "serial", None) or raw.get("litterRobotSerial") or "",
            "isOnline": is_online,
            "statusCode": status_code or "UNKNOWN",
            "statusText": str(status_text),
            "wasteDrawerLevel": drawer_level,
            "isWasteDrawerFull": is_drawer_full,
            "litterLevel": litter_level,
            "litterLevelState": litter_state or "OK",
            "hopperStatus": hopper_status or ("ENABLED" if hopper_enabled else "UNKNOWN"),
            "hopperFault": hopper_fault or "",
            "hopperEnabled": hopper_enabled,
            "lastPetWeightLbs": pet_weight,
            "cycleCount": cycle_count,
            "updatedAt": utc_now_iso(),
        }

    def record_visit(self, timestamp_iso: str, weight_lbs: float, explicit_cat: str = None, source: str = "history") -> bool:
        if weight_lbs is None or weight_lbs < MIN_CAT_WEIGHT_LBS or weight_lbs > MAX_CAT_WEIGHT_LBS:
            return False

        weight_lbs = round(float(weight_lbs), 2)
        visit_ts = parse_iso_ts(timestamp_iso) or time.time()
        visits = self.persisted.setdefault("visits", [])

        # Deduplicate visits within +/- 6 minutes that have similar weight (+/- 0.5 lbs)
        for existing in visits[:60]:
            ex_ts = parse_iso_ts(existing.get("timestamp", ""))
            ex_w = float(existing.get("weightLbs", 0))
            if abs(ex_ts - visit_ts) <= 360 and abs(ex_w - weight_lbs) <= 0.5:
                changed_existing = False
                if explicit_cat and existing.get("autoMatched", True):
                    existing["catName"] = explicit_cat
                    existing["autoMatched"] = False
                    changed_existing = True
                if source in ("history", "pet_profile") and existing.get("source") == "live":
                    existing["timestamp"] = timestamp_iso
                    existing["weightLbs"] = weight_lbs
                    existing["source"] = source
                    changed_existing = True
                return changed_existing

        cats = self.get_active_cats()
        cat_name = explicit_cat or match_cat_by_weight(weight_lbs, cats)
        visit_id = hashlib.sha1(f"{int(visit_ts // 60)}:{weight_lbs:.2f}".encode("utf-8")).hexdigest()[:12]

        visits.append(
            {
                "id": visit_id,
                "timestamp": timestamp_iso,
                "weightLbs": weight_lbs,
                "catName": cat_name,
                "autoMatched": not bool(explicit_cat),
                "source": source,
            }
        )
        visits.sort(key=lambda item: parse_iso_ts(item.get("timestamp", "")), reverse=True)
        self.persisted["visits"] = visits[:MAX_STORED_VISITS]
        return True

    async def refresh_pets_and_history(self) -> bool:
        if not self.account or not self.robot:
            return False

        changed = False

        # 1. Refresh registered Whisker pets & per-pet weight history
        try:
            if hasattr(self.account, "load_pets"):
                await self.account.load_pets()
            pets_list = getattr(self.account, "pets", None) or []
            cloud_pets = []
            for p in pets_list:
                p_name = getattr(p, "name", None)
                p_weight = getattr(p, "weight", None)
                if p_name:
                    clean_p_name = str(p_name).strip()
                    try:
                        w_val = round(float(p_weight), 2) if p_weight is not None else 0.0
                    except (TypeError, ValueError):
                        w_val = 0.0
                    cloud_pets.append({"name": clean_p_name, "weightLbs": w_val})

                    # Ingest per-pet SmartScale weight history directly from Whisker pet profile
                    w_hist = getattr(p, "weight_history", None) or []
                    for wm in w_hist:
                        wm_ts = getattr(wm, "timestamp", None)
                        wm_w = getattr(wm, "weight", None)
                        if isinstance(wm_ts, datetime) and wm_w is not None:
                            if wm_ts.tzinfo is None:
                                wm_ts = wm_ts.replace(tzinfo=timezone.utc)
                            wm_iso = wm_ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                            if self.record_visit(wm_iso, float(wm_w), explicit_cat=clean_p_name, source="pet_profile"):
                                changed = True

            if cloud_pets and cloud_pets != self.persisted.get("cloudPets"):
                self.persisted["cloudPets"] = cloud_pets
                if not self.persisted.get("customCats"):
                    self.rematch_auto_visits()
                changed = True
        except Exception as err:
            print(f"[Litter] Notice loading pets: {err}")

        # 2. Fetch recent activity history for weight readings and hopper warnings
        try:
            history = await self.robot.get_activity_history(limit=60)
            hopper_history_alert = None

            for entry in reversed(history or []):
                ts_obj = getattr(entry, "timestamp", None)
                if isinstance(ts_obj, datetime):
                    if ts_obj.tzinfo is None:
                        ts_obj = ts_obj.replace(tzinfo=timezone.utc)
                    ts_iso = ts_obj.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                else:
                    ts_iso = str(ts_obj) if ts_obj else utc_now_iso()

                text = str(getattr(entry, "text", "") or getattr(entry, "action", "") or "")
                code = normalize_enum_str(getattr(entry, "action", None) or getattr(entry, "status", None))

                # Parse weight in lbs (or convert from kg if needed)
                weight_val = None
                m_lbs = WEIGHT_REGEX.search(text)
                if m_lbs:
                    weight_val = float(m_lbs.group(1))
                else:
                    m_kg = KG_REGEX.search(text)
                    if m_kg:
                        weight_val = round(float(m_kg.group(1)) * 2.20462, 2)

                if weight_val is not None:
                    if self.record_visit(ts_iso, weight_val, source="history"):
                        changed = True

                lower_text = text.lower()
                if "hopper" in lower_text:
                    if any(k in lower_text for k in ("low", "empty", "out of litter", "refill", "not enough")):
                        hopper_history_alert = {"type": "low", "text": text, "timestamp": ts_iso}
                    elif any(k in lower_text for k in ("fault", "jam", "motor", "short", "error")):
                        hopper_history_alert = {"type": "fault", "text": text, "timestamp": ts_iso}
                    elif any(k in lower_text for k in ("dispens", "ready", "active", "refilled")):
                        hopper_history_alert = None

            self.persisted["recentHopperHistorySignal"] = hopper_history_alert
            self.last_history_fetch = time.monotonic()
        except Exception as err:
            print(f"[Litter] Notice fetching activity history: {err}")

        return changed

    def evaluate_alerts(self, snap: dict) -> list:
        """
        Strictly evaluates ONLY the 3 user-approved alert conditions:
          1. drawer_full   — Waste drawer is full
          2. hopper_low    — LitterHopper needs more litter
          3. hardware_fault — Something is genuinely wrong/stuck
        Never fires notifications for routine visits or cleaning cycles.
        """
        now = time.time()
        tracker = self.persisted.setdefault("alertTracker", {})
        threshold = int(self.config.get("DRAWER_FULL_THRESHOLD", 95))
        notifications_to_send = []
        active_banners = []

        # --- CONDITION 1: Waste Drawer Full ---
        drawer_pct = snap.get("wasteDrawerLevel")
        is_drawer_full = bool(snap.get("isWasteDrawerFull")) or (
            drawer_pct is not None and drawer_pct >= threshold
        )
        d_state = tracker.setdefault("drawer_full", {"since": None, "notified": False})

        if is_drawer_full:
            if not d_state["since"]:
                d_state["since"] = now
            pct_label = f" ({drawer_pct}%)" if drawer_pct is not None else ""
            msg = f"Waste drawer is full{pct_label} and ready to be emptied."
            active_banners.append({"key": "drawer_full", "severity": "warning", "title": "Waste Drawer Full", "body": msg})
            # 60-second debounce to avoid optical sensor dust blips during rotation
            if not d_state["notified"] and (now - d_state["since"]) >= 60:
                d_state["notified"] = True
                d_state["notifiedAt"] = utc_now_iso()
                notifications_to_send.append(("litter.exe — Waste Drawer Full", msg, "drawer_full"))
        else:
            # Hysteresis reset: clear once drawer is emptied (< 65% and flag cleared)
            if drawer_pct is None or drawer_pct < 65:
                d_state["since"] = None
                d_state["notified"] = False

        # --- CONDITION 2: LitterHopper Needs More Litter ---
        # Note: LitterHopper has NO physical sensor inside its reservoir; Whisker infers EMPTY
        # from dispense heuristics and frequently false-positives for 1 cycle while the globe
        # bed is still 85-100% OPTIMAL. Only alert when the globe bed itself drops below OPTIMAL.
        hopper_status = snap.get("hopperStatus", "")
        litter_state = snap.get("litterLevelState", "")
        litter_pct = snap.get("litterLevel")
        bed_is_healthy = litter_state in ("OPTIMAL", "OVERFILL", "GOOD", "HIGH") and (
            litter_pct is None or litter_pct >= 70
        )

        explicit_hopper_low = any(
            token in hopper_status for token in ("LOW", "EMPTY", "NOT_ENOUGH", "REFILL", "DEPLETED")
        )
        globe_litter_depleted = litter_state in ("LOW", "EMPTY", "CRITICAL", "NEEDS_REFILL", "ADD_LITTER", "REFILL") or (
            litter_pct is not None and litter_pct < 65
        )

        # Require actual bed depletion (not just a transient hopperStatus=EMPTY while bed is 90% OPTIMAL)
        hopper_truly_needs_litter = globe_litter_depleted or (explicit_hopper_low and not bed_is_healthy)

        h_state = tracker.setdefault("hopper_low", {"since": None, "notified": False})
        if hopper_truly_needs_litter:
            if not h_state["since"]:
                h_state["since"] = now
            debounce_secs = 180 if (explicit_hopper_low and globe_litter_depleted) else 900
            detail = "LitterHopper is out of litter and globe bed is dropping — please refill."
            if not explicit_hopper_low and globe_litter_depleted:
                detail = f"Globe litter bed is {humanize_code(litter_state)} ({litter_pct}%) — LitterHopper needs litter."
            active_banners.append({"key": "hopper_low", "severity": "warning", "title": "LitterHopper Low", "body": detail})
            if not h_state["notified"] and (now - h_state["since"]) >= debounce_secs:
                h_state["notified"] = True
                h_state["notifiedAt"] = utc_now_iso()
                notifications_to_send.append(("litter.exe — Refill LitterHopper", detail, "hopper_low"))
        else:
            if bed_is_healthy:
                h_state["since"] = None
                h_state["notified"] = False

        # --- CONDITION 3: Genuine Hardware / Stuck Fault ---
        status_code = snap.get("statusCode", "")
        hopper_fault = snap.get("hopperFault", "")
        is_online = snap.get("isOnline", True)

        fault_reason = None
        fault_debounce = 180  # Default 3 minutes for mechanical/pinch faults

        if not is_online:
            fault_reason = "Litter-Robot 4 has been offline for over 90 minutes."
            fault_debounce = 5400  # 90 minutes
        elif any(k in status_code for k in ("PINCH", "SPF")) or status_code == "PD":
            fault_reason = "Anti-pinch safety fault triggered — check the waste port for obstructions."
            fault_debounce = 180
        elif any(k in status_code for k in ("TORQUE", "OTF", "MOTOR_FAULT", "DUMP_POSITION", "DPF", "HOME_POSITION", "HPF")):
            fault_reason = f"Mechanical fault detected ({snap.get('statusText')})."
            fault_debounce = 180
        elif any(k in hopper_fault for k in ("FAULT", "MOTOR", "SHORT", "JAM", "AMPS")) or any(
            k in hopper_status for k in ("FAULT", "MOTOR_OT", "SHORT", "JAM")
        ):
            fault_reason = f"LitterHopper mechanical fault ({humanize_code(hopper_fault or hopper_status)})."
            fault_debounce = 180
        elif status_code in ("BR", "BONNET_REMOVED"):
            fault_reason = "Bonnet has been detached/unseated for over 10 minutes."
            fault_debounce = 600  # 10 minutes so cleaning doesn't trigger false alerts
        elif status_code in ("CSF", "CAT_SENSOR_FAULT", "CSI", "CAT_SENSOR_INTERRUPTED"):
            fault_reason = f"Globe paused mid-cycle for over 15 minutes ({snap.get('statusText')})."
            fault_debounce = 900  # 15 minutes so curious cats peeking in never trigger alerts

        f_state = tracker.setdefault("hardware_fault", {"since": None, "notified": False, "lastCode": None})
        if fault_reason:
            current_sig = status_code if is_online else "OFFLINE"
            if f_state.get("lastCode") != current_sig:
                f_state["since"] = now
                f_state["lastCode"] = current_sig
                f_state["notified"] = False
            elif not f_state["since"]:
                f_state["since"] = now

            elapsed = now - f_state["since"]
            # Show banner once fault persists > 60s (or immediately for pinch/mechanical)
            if elapsed >= min(60, fault_debounce) or fault_debounce <= 180:
                active_banners.append(
                    {
                        "key": "hardware_fault",
                        "severity": "critical",
                        "title": "Hardware Fault",
                        "body": fault_reason,
                    }
                )
            if not f_state["notified"] and elapsed >= fault_debounce:
                f_state["notified"] = True
                f_state["notifiedAt"] = utc_now_iso()
                notifications_to_send.append(("litter.exe — Attention Needed", fault_reason, "hardware_fault"))
        else:
            if is_online and status_code in ("RDY", "READY", "CCC", "CLEAN_CYCLE_COMPLETE", "SLP", "SLEEP_MODE"):
                f_state["since"] = None
                f_state["notified"] = False
                f_state["lastCode"] = None

        self.persisted["activeAlerts"] = active_banners

        for title, body, tag in notifications_to_send:
            self.persisted.setdefault("lastAlertLog", []).insert(
                0, {"timestamp": utc_now_iso(), "title": title, "body": body, "tag": tag}
            )
            asyncio.create_task(self.dispatch_web_push(title=title, body=body, tag=tag))

        return notifications_to_send

    async def dispatch_web_push(self, title: str, body: str, tag: str = "litter-alert", target_hash: str = None) -> dict:
        if not self.subscriptions:
            print(f"[Push] Alert queued ({title}) — 0 subscribed browsers.")
            return {"sent": 0, "failed": 0}

        vapid_sub = str(self.config.get("VAPID_SUBJECT", "mailto:admin@g-arcy.com")).strip()
        if not vapid_sub.startswith(("mailto:", "https://")):
            vapid_sub = f"mailto:{vapid_sub}"

        payload = json.dumps(
            {
                "title": title,
                "body": body,
                "tag": tag,
                "url": "/litter/",
                "timestamp": utc_now_iso(),
            }
        )

        loop = asyncio.get_running_loop()
        sent = 0
        failed = 0
        expired_hashes = set()

        for sub_entry in list(self.subscriptions):
            sub_info = sub_entry.get("subscription")
            ep = (sub_info or {}).get("endpoint", "")
            ep_hash = hash_endpoint(ep)
            if target_hash and ep_hash != target_hash:
                continue

            parsed = urlparse(ep)
            aud = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else None
            claims = {"sub": vapid_sub}
            if aud:
                claims["aud"] = aud

            def _send_one(s_info=sub_info, c_dict=claims):
                return webpush(
                    subscription_info=s_info,
                    data=payload,
                    vapid_private_key=VAPID_PEM_FILE,
                    vapid_claims=dict(c_dict),
                    ttl=43200,
                )

            try:
                await loop.run_in_executor(None, _send_one)
                sent += 1
                print(f"[Push] Delivered '{title}' to device {ep_hash}")
            except WebPushException as wp_err:
                failed += 1
                status_code = getattr(getattr(wp_err, "response", None), "status_code", None)
                print(f"[Push] Failed for device {ep_hash} (HTTP {status_code}): {wp_err}")
                if status_code in (404, 410):
                    expired_hashes.add(ep_hash)
            except Exception as err:
                failed += 1
                print(f"[Push] Unexpected error for device {ep_hash}: {err}")

        if expired_hashes:
            self.subscriptions = [
                s for s in self.subscriptions if hash_endpoint((s.get("subscription") or {}).get("endpoint", "")) not in expired_hashes
            ]
            self.save_subscriptions()
            await self.push_state_to_express()

        return {"sent": sent, "failed": failed}

    def build_public_state(self) -> dict:
        configured = has_valid_credentials(self.config)
        snap = dict(self.persisted.get("robotSnapshot") or {})
        if not snap:
            snap = {
                "name": "Litter-Robot 4",
                "serial": "",
                "isOnline": False,
                "statusCode": "SETUP_REQUIRED" if not configured else "CONNECTING",
                "statusText": "Whisker Credentials Needed in config.json" if not configured else "Connecting to Whisker...",
                "wasteDrawerLevel": None,
                "isWasteDrawerFull": False,
                "litterLevel": None,
                "litterLevelState": "UNKNOWN",
                "hopperStatus": "UNKNOWN",
                "hopperFault": "",
                "hopperEnabled": None,
                "lastPetWeightLbs": None,
                "cycleCount": None,
                "updatedAt": utc_now_iso(),
            }

        sub_hashes = [
            hash_endpoint((s.get("subscription") or {}).get("endpoint", ""))
            for s in self.subscriptions
            if (s.get("subscription") or {}).get("endpoint")
        ]

        return {
            "setupRequired": not configured,
            "connected": self.connected,
            "lastError": self.last_error,
            "vapidPublicKey": self.vapid_public_key,
            "subscriberCount": len(sub_hashes),
            "subscriberHashes": sub_hashes,
            "robot": snap,
            "cats": self.get_active_cats(),
            "customCats": self.persisted.get("customCats") or [],
            "cloudPets": self.persisted.get("cloudPets") or [],
            "visits": (self.persisted.get("visits") or [])[:MAX_PUBLIC_VISITS],
            "activeAlerts": self.persisted.get("activeAlerts") or [],
            "lastAlertLog": (self.persisted.get("lastAlertLog") or [])[:10],
            "syncedAt": utc_now_iso(),
        }

    async def push_state_to_express(self) -> None:
        async with self.sync_lock:
            payload = self.build_public_state()
            try:
                if self.http_session and not self.http_session.closed:
                    async with self.http_session.post(
                        EXPRESS_SYNC_URL,
                        json=payload,
                        timeout=ClientTimeout(total=5),
                    ) as resp:
                        await resp.read()
            except Exception:
                # Express server may still be booting; it also pulls GET /state on demand
                pass

    async def on_robot_update(self) -> None:
        if not self.robot:
            return
        snap = self.extract_robot_snapshot(self.robot)
        prev_status = self.last_status_code
        cur_status = snap.get("statusCode")
        self.last_status_code = cur_status

        # Capture live weight readings when a cat finishes visiting / cycling (skip initial boot seed)
        cur_weight = snap.get("lastPetWeightLbs")
        if cur_weight and MIN_CAT_WEIGHT_LBS <= cur_weight <= MAX_CAT_WEIGHT_LBS:
            if self.last_pet_weight_seen is None:
                self.last_pet_weight_seen = cur_weight
            else:
                weight_changed = abs(cur_weight - self.last_pet_weight_seen) >= 0.05
                finished_visit = prev_status in (
                    "CD",
                    "CAT_DETECTED",
                    "CST",
                    "CAT_SENSOR_TIMING",
                    "CCP",
                    "CLEAN_CYCLE",
                ) and cur_status in ("CCC", "CLEAN_CYCLE_COMPLETE", "RDY", "READY", "CST", "CAT_SENSOR_TIMING")

                if weight_changed or finished_visit:
                    self.last_pet_weight_seen = cur_weight
                    self.record_visit(utc_now_iso(), cur_weight, source="live")

        self.persisted["robotSnapshot"] = snap
        self.evaluate_alerts(snap)
        self.save_persisted()
        await self.push_state_to_express()

        # Schedule a quick history pull shortly after a clean cycle finishes
        if prev_status != cur_status and cur_status in ("CCC", "CLEAN_CYCLE_COMPLETE", "RDY", "READY"):
            asyncio.create_task(self.delayed_history_sync(8.0))

    async def delayed_history_sync(self, delay_sec: float) -> None:
        await asyncio.sleep(delay_sec)
        if await self.refresh_pets_and_history():
            if self.robot:
                snap = self.extract_robot_snapshot(self.robot)
                self.persisted["robotSnapshot"] = snap
                self.evaluate_alerts(snap)
            self.save_persisted()
            await self.push_state_to_express()

    async def handle_command(self, body: dict) -> dict:
        action = str(body.get("action", "")).strip()

        if action == "subscribe_push":
            sub = body.get("subscription")
            if not isinstance(sub, dict) or not sub.get("endpoint") or not isinstance(sub.get("keys"), dict):
                return {"success": False, "error": "Invalid Web Push subscription payload"}

            ep_hash = hash_endpoint(sub["endpoint"])
            label = str(body.get("label", "Phone/Browser"))[:60]
            self.subscriptions = [
                s for s in self.subscriptions
                if hash_endpoint((s.get("subscription") or {}).get("endpoint", "")) != ep_hash
            ]
            self.subscriptions.append(
                {
                    "hash": ep_hash,
                    "label": label,
                    "subscription": sub,
                    "createdAt": utc_now_iso(),
                }
            )
            self.save_subscriptions()
            await self.push_state_to_express()

            if body.get("sendConfirmation", True):
                await self.dispatch_web_push(
                    title="litter.exe — Critical Alerts Enabled",
                    body="You will ONLY be notified if the drawer is full, the LitterHopper needs litter, or a real fault occurs.",
                    tag="litter-welcome",
                    target_hash=ep_hash,
                )
            return {"success": True, "subscriberHash": ep_hash, "subscriberCount": len(self.subscriptions)}

        if action == "unsubscribe_push":
            target_ep = str(body.get("endpoint", ""))
            target_hash = str(body.get("endpointHash", "")) or (hash_endpoint(target_ep) if target_ep else "")
            before = len(self.subscriptions)
            self.subscriptions = [
                s for s in self.subscriptions
                if hash_endpoint((s.get("subscription") or {}).get("endpoint", "")) != target_hash
            ]
            self.save_subscriptions()
            await self.push_state_to_express()
            return {"success": True, "removed": before - len(self.subscriptions)}

        if action == "test_push":
            target_hash = body.get("endpointHash")
            result = await self.dispatch_web_push(
                title="litter.exe — Test Alert",
                body="Push delivery works! Routine cycles stay silent; only Drawer Full, Hopper Low, or Faults will buzz.",
                tag="litter-test",
                target_hash=target_hash,
            )
            return {"success": result["sent"] > 0, **result}

        if action == "save_cats":
            raw_cats = body.get("cats")
            if not isinstance(raw_cats, list):
                return {"success": False, "error": "cats must be an array"}
            cleaned = []
            for item in raw_cats[:10]:
                if isinstance(item, dict):
                    name = str(item.get("name", "")).strip()[:32]
                    try:
                        w = round(float(item.get("weightLbs", 0)), 2)
                    except (TypeError, ValueError):
                        w = 0.0
                    if name and w > 0:
                        cleaned.append({"name": name, "weightLbs": w})
            self.persisted["customCats"] = cleaned
            self.rematch_auto_visits()
            self.save_persisted()
            await self.push_state_to_express()
            return {"success": True, "cats": cleaned}

        if action == "refresh":
            if self.robot:
                await self.robot.refresh()
                await self.refresh_pets_and_history()
                await self.on_robot_update()
                return {"success": True, "message": "Refreshed from Litter-Robot 4"}
            return {"success": False, "error": "Robot not connected yet"}

        if action == "clean_cycle":
            if not self.robot:
                return {"success": False, "error": "Robot not connected yet"}
            await self.robot.start_cleaning()
            await asyncio.sleep(2.0)
            await self.robot.refresh()
            await self.on_robot_update()
            return {"success": True, "message": "Clean cycle started"}

        if action == "reset":
            if not self.robot:
                return {"success": False, "error": "Robot not connected yet"}
            if hasattr(self.robot, "reset"):
                await self.robot.reset()
            await asyncio.sleep(2.0)
            await self.robot.refresh()
            await self.on_robot_update()
            return {"success": True, "message": "Robot sensor/drawer gauge reset"}

        return {"success": False, "error": f"Unknown action '{action}'"}

    async def whisker_monitor_loop(self) -> None:
        backoff = 15
        while True:
            self.config = load_runtime_config()
            if not has_valid_credentials(self.config):
                self.connected = False
                self.last_error = None
                await self.push_state_to_express()
                await asyncio.sleep(15)
                continue

            account = Account()
            try:
                print("[Whisker] Authenticating with Whisker API...")
                # Authenticate Cognito session without calling deprecated LR3 REST endpoint (v2.api.whisker)
                await account.connect(
                    username=self.config["WHISKER_EMAIL"].strip(),
                    password=self.config["WHISKER_PASSWORD"],
                    load_robots=False,
                    subscribe_for_updates=False,
                )

                # Query LR4 GraphQL endpoint directly so deprecated LR3 403 does not abort discovery
                robots = []
                if LitterRobot4 is not None and LITTER_ROBOT_4_MODEL is not None:
                    resp = await account.session.post(
                        LR4_ENDPOINT,
                        json={
                            "query": f"""
                                query GetLR4($userId: String!) {{
                                    getLitterRobot4ByUser(userId: $userId) {LITTER_ROBOT_4_MODEL}
                                }}
                            """,
                            "variables": {"userId": account.user_id},
                        },
                    )
                    lr4_rows = ((resp or {}).get("data") or {}).get("getLitterRobot4ByUser") or []
                    for r_data in lr4_rows:
                        if isinstance(r_data, dict) and r_data.get(LitterRobot4._data_serial) is not None:
                            r_obj = LitterRobot4(data=r_data, account=account)
                            try:
                                await r_obj.subscribe()
                            except Exception as sub_err:
                                print(f"[Whisker] WebSocket subscribe notice (polling remains active): {sub_err}")
                            account._robots.append(r_obj)
                            robots.append(r_obj)
                else:
                    await account.load_robots(subscribe_for_updates=True)
                    robots = getattr(account, "robots", [])

                if not robots:
                    raise RuntimeError("Authenticated, but no Litter-Robot 4 found on this Whisker account.")

                self.account = account
                self.robot = robots[0]
                self.connected = True
                self.last_error = None
                backoff = 15
                print(f"[Whisker] Connected to {getattr(self.robot, 'name', 'Litter-Robot 4')}!")

                if hasattr(self.robot, "on"):
                    try:
                        self.robot.on("update", lambda: asyncio.create_task(self.on_robot_update()))
                    except Exception:
                        pass

                await self.refresh_pets_and_history()
                await self.on_robot_update()

                # Periodic poll loop (90s robot state refresh, 180s history refresh)
                while True:
                    await asyncio.sleep(90)
                    new_cfg = load_runtime_config()
                    if (
                        new_cfg.get("WHISKER_EMAIL") != self.config.get("WHISKER_EMAIL")
                        or new_cfg.get("WHISKER_PASSWORD") != self.config.get("WHISKER_PASSWORD")
                    ):
                        print("[Whisker] Credentials updated in config.json; reconnecting...")
                        break

                    self.config = new_cfg
                    await self.robot.refresh()
                    if (time.monotonic() - self.last_history_fetch) >= 180:
                        await self.refresh_pets_and_history()
                    await self.on_robot_update()

            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.connected = False
                self.last_error = str(err)
                print(f"[Whisker] Connection error (retrying in {backoff}s): {err}")
                if self.persisted.get("robotSnapshot"):
                    snap = dict(self.persisted["robotSnapshot"])
                    self.evaluate_alerts(snap)
                    self.save_persisted()
                await self.push_state_to_express()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 300)
            finally:
                try:
                    await account.disconnect()
                except Exception:
                    pass
                self.account = None
                self.robot = None


async def run_daemon() -> None:
    service = LitterMonitorService()
    service.http_session = ClientSession()

    async def handle_get_state(_request: web.Request) -> web.Response:
        return web.json_response(service.build_public_state())

    async def handle_post_cmd(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"success": False, "error": "Invalid JSON"}, status=400)
        try:
            result = await service.handle_command(body)
            status = 200 if result.get("success", False) else 400
            return web.json_response(result, status=status)
        except Exception as err:
            print(f"[IPC] Command error: {err}")
            return web.json_response({"success": False, "error": str(err)}, status=500)

    app = web.Application()
    app.router.add_get("/state", handle_get_state)
    app.router.add_post("/cmd", handle_post_cmd)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, LOOPBACK_HOST, LOOPBACK_PORT)
    await site.start()
    print(f"[Litter] Loopback IPC listening on http://{LOOPBACK_HOST}:{LOOPBACK_PORT}")

    # Initial sync to Express / Firestore
    await service.push_state_to_express()

    monitor_task = asyncio.create_task(service.whisker_monitor_loop())
    try:
        await monitor_task
    finally:
        await service.http_session.close()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(run_daemon())
    except KeyboardInterrupt:
        print("[Litter] Shutting down.")
