#-*- coding: utf-8 -*-
import os, sys, sqlite3, logging, asyncio, base64, requests, json, time, re, zipfile, shutil, platform, threading, io, subprocess, queue, socket
from xml.etree.ElementTree import Element, SubElement, tostring
from flask import Blueprint, render_template, request, session, redirect, url_for
from bs4 import BeautifulSoup as bs
from datetime import datetime
from urllib.parse import urljoin, urlparse, quote, urlsplit, urlunsplit
from apscheduler.triggers.cron import CronTrigger
from requests.adapters import HTTPAdapter
from urllib3.util import connection as urllib3_cn
import zlib

try:
    from curl_cffi import requests as cffi_requests
    HAS_CURL_CFFI = True
except ImportError:
    cffi_requests = None
    HAS_CURL_CFFI = False

# [필수 라이브러리 및 스케줄러]
try:
    from flask_paginate import Pagination, get_page_args
except ImportError:
    os.system('pip install flask_paginate')
    from flask_paginate import Pagination, get_page_args

try:
    from pages.main_page import scheduler, logger
except:
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s - %(message)s')
    logger = logging.getLogger("WebtoonReceiver")

webtoon = Blueprint('webtoon', __name__, url_prefix='/webtoon')

# --- [1. 경로 및 DB 설정] ---
at = os.path.splitdrive(os.getcwd()) if platform.system() == 'Windows' else ('', '/data')
LIST_DB = at[0] + '/data/db/webtoon_list.db'
STATUS_DB = at[0] + '/data/db/webtoon_status.db'
COOKIE_FILE = os.path.join(os.path.dirname(STATUS_DB), 'webtoon_cookies.json')
WEBTOON_PATH = at[0] + '/data/webtoon'
SITE_CONFIG_FILE = at[0] + '/data/site_config.json'
BOT_TOKEN_FILE = at[0] + '/data/bot_token.json'
TRAP_SKIP_JSON_FILE = at[0] + '/data/trap_skip_list.json'
DEFAULT_WEBTOON_BASE_URL = "https://016.toonkor.net"

WT_DAY_LABELS: dict[int, str] = {
    0: "일",
    1: "월",
    2: "화",
    3: "수",
    4: "목",
    5: "금",
    6: "토",
}

IMPERSONATE_PROFILES: tuple[str, ...] = (
    "chrome",
    "safari",
    "firefox",
    "edge",
    "chrome_android",
    "safari_ios",
)

# requests/urllib3 폴백 시 IPv6 시도 꼬임 방지를 위한 IPv4 고정
urllib3_cn.allowed_gai_family = lambda: socket.AF_INET

# 트랩 이미지 판별용 dHash(16진수 문자열 목록) 및 Hamming distance 임계값
TRAP_DHASH_HEXES: set[str] = {
    "96130f0b00480000",
    "17130f0240000000",
    "96130f0b00400200",
    "c4170b0f03000000",
    "17170f0240000000",
    "96130f0b00400000",
    "16130f0a94000000",
    "e817130f0b224000",
    "86130f0f02080000",
    "e817130d0b130000",
    "16130f0ba4000000",
    "96130f0f02280000",
    "17170f0248000000",
    "84170b0f03020800",
    "96130f0b12480000",
    "84130f0f22480000",
    "16130f0bc0000000",
    "16130f0b20000000",
    "17130f02a8000000",
    "e817130f0b030000",
    "16130f0b64000000",
    "96130f0b10000000",
    "84170f0f03040100",
    "96130f0b02000000",
    "96130f0b00040100",
    "86130f0b00000200",
    "16130f0b50000000",
    "86130f0f02080200",
    "96130f0b00040000",
    "96130f0b00000000",
    "96130f0b92000000",
    "96130f0b00080000",
    "17130f0248000000",
    "e417130f0b004000",
    "17130f0244000000",
    "e817134d0f030040",
    "16130f0b50480000",
}
TRAP_HAMMING_THRESHOLD: int = 6

DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
    'Accept': 'image/avif,image/webp,image/apng,image/*,*/*;q=0.8',
    'Accept-Language': 'ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7',
    'Cache-Control': 'no-cache',
}

os.makedirs(WEBTOON_PATH, exist_ok=True)
os.makedirs(os.path.dirname(LIST_DB), exist_ok=True)

# --- [병합 직후 즉시 다운로드용 단일 워커 큐] ---
_INSTANT_QUEUE: queue.Queue = queue.Queue()
_INSTANT_STATE_LOCK = threading.Lock()
_INSTANT_PENDING_KEYS: set[tuple[int, str, str]] = set()
_INSTANT_ACTIVE_KEY: tuple[int, str, str] | None = None
_INSTANT_WORKER_THREAD: threading.Thread | None = None
_INSTANT_OPTIONS = {"compress": "1", "cbz": "1", "gbun": "all"}


def log_and_print(msg, level="info"):
    """출력과 로그 기록을 동시에 처리하는 통합 함수"""
    if level == "info":
        logger.info(msg)
    elif level == "error":
        logger.error(msg)
    elif level == "warning":
        logger.warning(msg)
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def get_today_wt_day(sunday_is_zero: bool = True) -> int:
    """오늘 요일에 해당하는 wt_day 번호를 반환합니다. (기본: 일=0, 월=1, ..., 토=6)"""
    wd = datetime.now().weekday()
    if sunday_is_zero:
        return (wd + 1) % 7
    return wd


def _parse_wt_day(raw_val) -> int | None:
    """wt_day 값을 0~6 범위의 정수로 파싱합니다. 없거나 유효하지 않으면 None을 반환합니다."""
    if raw_val is None or raw_val == "" or isinstance(raw_val, bool):
        return None
    try:
        day_int = int(raw_val)
        return day_int if 0 <= day_int <= 6 else None
    except (ValueError, TypeError):
        return None


def _resolve_alim_wt_day_filter(raw_wt_day: str | None) -> tuple[str, int | None, str]:
    """
    alim_list 요일 필터('all', 'today', '0'~'6')를 해석합니다.
    반환: (filter_key, target_day_int_or_none, display_label)
    """
    key = str(raw_wt_day or "all").strip().lower()
    if key == "today":
        today_num = get_today_wt_day(sunday_is_zero=True)
        return "today", today_num, f"오늘 ({WT_DAY_LABELS.get(today_num, today_num)})"
    parsed = _parse_wt_day(key)
    if parsed is not None:
        return str(parsed), parsed, f"{WT_DAY_LABELS.get(parsed, parsed)}요일"
    return "all", None, "전체"


def _parse_is_adult(raw_val, fallback_ep_type: str | None = None) -> int:
    """IS_ADULT 값을 0 또는 1 정수로 정규화합니다."""
    if raw_val is not None and raw_val != "":
        if isinstance(raw_val, bool):
            return 1 if raw_val else 0
        try:
            return 1 if int(raw_val) == 1 else 0
        except (ValueError, TypeError):
            s = str(raw_val).strip().lower()
            if s in ("true", "1", "yes", "y", "adult"):
                return 1
            if s in ("false", "0", "no", "n", "normal"):
                return 0
    if fallback_ep_type and str(fallback_ep_type).strip().lower() == "adult":
        return 1
    return 0


def _resolve_gbun_filter(gbun: str | None) -> tuple[str, list[int], str]:
    """
    gbun 값('all', 'normal', 'adult')에 따라 조회할 IS_ADULT 목록과 락 태그를 반환합니다.
    반환: (normalized_gbun, allowed_adult_flags, lock_tag)
    """
    g = str(gbun or "all").strip().lower()
    if g == "adult":
        return "adult", [1], "adult"
    if g == "normal":
        return "normal", [0], "normal"
    return "all", [0, 1], "all"


def _cleanup_stale_lock_file(lock_file: str, stale_sec: int = 6 * 3600) -> bool:
    """죽은 PID이거나 오래된 Lock 파일을 정리하고, 현재 활성 Lock이 남아 있는지 반환합니다."""
    if not os.path.exists(lock_file):
        return False

    should_remove = False
    try:
        age_sec = time.time() - os.path.getmtime(lock_file)
        with open(lock_file, "r", encoding="utf-8") as f:
            raw_lock = f.read().strip()
        pid = int(raw_lock.split(":", 1)[0]) if ":" in raw_lock else int(raw_lock)
        if pid > 0:
            try:
                os.kill(pid, 0)
                if age_sec > stale_sec:
                    should_remove = True
            except ProcessLookupError:
                should_remove = True
            except PermissionError:
                if age_sec > stale_sec:
                    should_remove = True
        elif age_sec > stale_sec:
            should_remove = True
    except Exception:
        should_remove = True

    if should_remove:
        try:
            os.remove(lock_file)
            log_and_print(f"🧹 이전 비정상 종료 Lock 파일 정리 완료: {os.path.basename(lock_file)}", "warning")
        except Exception as e:
            log_and_print(f"⚠️ 기존 Lock 파일 제거 실패 ({os.path.basename(lock_file)}): {e}", "warning")

    return os.path.exists(lock_file)


def _is_any_down_lock_active(target_gbun: str | None = None) -> bool:
    """대상 구분과 겹칠 수 있는 다운로드 Lock 파일이 현재 살아 있는지 확인합니다."""
    db_dir = os.path.dirname(STATUS_DB)
    g = str(target_gbun or "all").strip().lower()
    if g == "normal":
        tags = ("normal", "all")
    elif g == "adult":
        tags = ("adult", "all")
    else:
        tags = ("all", "normal", "adult")

    for tag in tags:
        lock_file = os.path.join(db_dir, f"copytoon_{tag}.lock")
        if _cleanup_stale_lock_file(lock_file):
            return True
    return False


def update_instant_download_options(compress: str | None = None, cbz: str | None = None, gbun: str | None = None):
    """수집 스케줄 시작 시 전달된 압축/CBZ/구분 옵션을 갱신합니다."""
    with _INSTANT_STATE_LOCK:
        if compress is not None and str(compress).strip() in ("0", "1"):
            _INSTANT_OPTIONS["compress"] = str(compress).strip()
        if cbz is not None and str(cbz).strip() in ("0", "1"):
            _INSTANT_OPTIONS["cbz"] = str(cbz).strip()
        if gbun is not None and str(gbun).strip().lower() in ("all", "normal", "adult"):
            _INSTANT_OPTIONS["gbun"] = str(gbun).strip().lower()


def _is_episode_already_done(is_adult: int, title: str, subtitle: str) -> bool:
    """이미 완료(STATUS.COMPLETE == 'True')된 회차인지 확인합니다."""
    try:
        with get_status_db() as con_s:
            done_row = con_s.execute(
                "SELECT COMPLETE FROM STATUS WHERE TITLE = ? AND SUBTITLE = ?",
                (title, subtitle),
            ).fetchone()
            return bool(done_row and str(done_row["COMPLETE"] or "").strip() == "True")
    except Exception as e:
        logger.warning(f"회차 완료 상태 확인 실패 ({title} - {subtitle}): {e}")
        return False


def _instant_download_worker():
    """큐에서 꺼낸 회차를 대기 시간 제한 없이 1건씩 순차 다운로드하는 단일 워커"""
    global _INSTANT_ACTIVE_KEY
    while True:
        item = _INSTANT_QUEUE.get()
        try:
            if item is None:
                break

            is_adult, title, subtitle = item
            key = (int(is_adult), str(title), str(subtitle))

            with _INSTANT_STATE_LOCK:
                _INSTANT_PENDING_KEYS.discard(key)
                if _INSTANT_ACTIVE_KEY == key:
                    continue
                _INSTANT_ACTIVE_KEY = key
                opts = dict(_INSTANT_OPTIONS)

            try:
                if _is_episode_already_done(key[0], key[1], key[2]):
                    log_and_print(f"   ⏭️ [즉시 다운로드 스킵] 이미 완료된 회차: {key[1]} - {key[2]}")
                    continue

                item_gbun = "adult" if key[0] == 1 else "normal"
                target_gbun = opts.get("gbun") if opts.get("gbun") in ("all", "normal", "adult") else item_gbun
                if target_gbun != "all" and target_gbun != item_gbun:
                    target_gbun = item_gbun

                log_and_print(f"   ⚡ [수신 -> 즉시 다운로드] {key[1]} - {key[2]} (IS_ADULT={key[0]})")
                down(
                    opts.get("compress", "1"),
                    opts.get("cbz", "1"),
                    "True",
                    key[1],
                    key[2],
                    target_gbun,
                )
            finally:
                with _INSTANT_STATE_LOCK:
                    if _INSTANT_ACTIVE_KEY == key:
                        _INSTANT_ACTIVE_KEY = None
        except Exception as e:
            logger.error(f"즉시 다운로드 워커 오류: {e}")
        finally:
            _INSTANT_QUEUE.task_done()


def _ensure_instant_worker_started():
    """단일 즉시 다운로드 워커 스레드가 살아 있도록 보장합니다."""
    global _INSTANT_WORKER_THREAD
    with _INSTANT_STATE_LOCK:
        if _INSTANT_WORKER_THREAD is None or not _INSTANT_WORKER_THREAD.is_alive():
            _INSTANT_WORKER_THREAD = threading.Thread(
                target=_instant_download_worker,
                name="WebtoonInstantDownloadWorker",
                daemon=True,
            )
            _INSTANT_WORKER_THREAD.start()


def enqueue_merged_episode_download(is_adult: int, title: str, subtitle: str):
    """병합 완료된 미완료 회차를 중복 키 방지 후 단일 다운로드 워커 큐에 적재합니다."""
    clean_title = str(title or "").strip()
    clean_sub = str(subtitle or "").strip()
    if not clean_title or not clean_sub:
        return

    key = (_parse_is_adult(is_adult), clean_title, clean_sub)
    if _is_episode_already_done(key[0], key[1], key[2]):
        return

    _clear_trap_skip("adult" if key[0] == 1 else "normal", clean_title, clean_sub)
    _ensure_instant_worker_started()

    with _INSTANT_STATE_LOCK:
        if key == _INSTANT_ACTIVE_KEY or key in _INSTANT_PENDING_KEYS:
            log_and_print(f"   🔒 [중복 다운로드 무시] 이미 큐에 있음: {clean_title} - {clean_sub}")
            return
        _INSTANT_PENDING_KEYS.add(key)
        _INSTANT_QUEUE.put(key)


def load_bot_token_from_file(token_file: str = BOT_TOKEN_FILE) -> str:
    """bot_token.json 파일에서 봇 토큰 문자열을 읽어옵니다."""
    if not token_file or not os.path.exists(token_file):
        return ""
    try:
        with open(token_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, str):
            return data.strip()
        if isinstance(data, dict):
            for key in ("bot_token", "token", "TELEGRAM_TOKEN"):
                val = data.get(key)
                if val and str(val).strip():
                    return str(val).strip()
    except Exception as e:
        logger.warning(f"봇 토큰 파일 로드 실패 ({token_file}): {e}")
    return ""


def save_bot_token_to_file(token: str, token_file: str = BOT_TOKEN_FILE) -> bool:
    """봇 토큰을 bot_token.json 파일에 저장합니다."""
    clean_token = str(token or "").strip()
    if not clean_token:
        return False
    try:
        parent_dir = os.path.dirname(token_file)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)
        payload = {"bot_token": clean_token}
        if os.path.exists(token_file):
            try:
                with open(token_file, 'r', encoding='utf-8') as f:
                    existing = json.load(f)
                if isinstance(existing, dict):
                    existing["bot_token"] = clean_token
                    payload = existing
            except Exception:
                pass
        with open(token_file, 'w', encoding='utf-8') as f:
            json.dump(payload, f, indent=4, ensure_ascii=False)
        return True
    except Exception as e:
        logger.error(f"봇 토큰 파일 저장 실패 ({token_file}): {e}")
        return False


def sync_bot_token_between_file_and_db(token_file: str = BOT_TOKEN_FILE) -> str:
    """
    bot_token.json과 DB CONFIG('bot_token') 간 토큰을 동기화합니다.
    - 파일에 토큰이 있으면 DB CONFIG에 반영(추가/갱신)합니다.
    - 파일이 비어 있고 DB에 토큰이 있으면 파일에도 저장해 양쪽을 맞춥니다.
    """
    file_token = load_bot_token_from_file(token_file)
    db_token = (get_config('bot_token') or "").strip()

    if file_token:
        if file_token != db_token:
            set_config('bot_token', file_token)
            log_and_print("🔑 bot_token.json 토큰을 DB CONFIG에 반영(추가/갱신)했습니다.")
        return file_token

    if db_token:
        save_bot_token_to_file(db_token, token_file)
        return db_token

    return ""


def export_trap_skip_to_json(json_path: str = TRAP_SKIP_JSON_FILE):
    """TRAP_SKIP 테이블의 현재 목록을 JSON 파일로 실시간 동기화합니다."""
    try:
        with get_status_db() as con_t:
            rows = con_t.execute(
                """
                SELECT GBUN, TITLE, SUBTITLE, BLOCKED_CHG_COUNT, IS_ADULT, UPDATED_AT
                FROM TRAP_SKIP
                ORDER BY UPDATED_AT DESC, TITLE ASC, SUBTITLE ASC
                """
            ).fetchall()

        data = [
            {
                "gbun": r["GBUN"],
                "title": r["TITLE"],
                "subtitle": r["SUBTITLE"],
                "blocked_chg_count": r["BLOCKED_CHG_COUNT"],
                "is_adult": r["IS_ADULT"],
                "updated_at": r["UPDATED_AT"],
            }
            for r in rows
        ]

        parent_dir = os.path.dirname(json_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        tmp_path = json_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, json_path)
    except Exception as e:
        logger.warning(f"TRAP_SKIP JSON 동기화 실패 ({json_path}): {e}")


def compute_dhash_hex(image_path: str) -> str | None:
    """
    ffmpeg를 이용해 이미지를 9x8 그레이스케일 raw 픽셀로 변환한 뒤
    가로 인접 픽셀 비교 기반 64-bit dHash hex 문자열을 반환합니다.
    """
    if not os.path.exists(image_path) or os.path.getsize(image_path) <= 0:
        return None
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-v", "error",
                "-i", image_path,
                "-vf", "scale=9:8:flags=lanczos,format=gray",
                "-f", "rawvideo",
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )
        raw = proc.stdout
        if len(raw) != 72:
            return None

        bits = 0
        for row in range(8):
            offset = row * 9
            for col in range(8):
                bits = (bits << 1) | (1 if raw[offset + col] > raw[offset + col + 1] else 0)
        return f"{bits:016x}"
    except Exception as e:
        logger.warning(f"dHash 계산 실패 ({image_path}): {e}")
        return None


def hamming_distance_hex(h1: str, h2: str) -> int:
    """두 16진수 해시 문자열의 Hamming distance를 계산합니다."""
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except Exception:
        return 64


def is_trap_image(image_path: str) -> tuple[bool, str | None, int | None]:
    """
    이미지가 트랩(반복/가짜 컷)인지 판별합니다.
    반환: (is_trap, dhash_hex, min_distance)
    """
    if not TRAP_DHASH_HEXES:
        return False, None, None

    dhash = compute_dhash_hex(image_path)
    if not dhash:
        return False, None, None

    min_dist = min(hamming_distance_hex(dhash, trap_hex) for trap_hex in TRAP_DHASH_HEXES)
    return min_dist <= TRAP_HAMMING_THRESHOLD, dhash, min_dist


def get_active_base_url():
    """site_config.json의 latest_url 또는 설정된 base_url을 반환합니다."""
    cfg_url = get_config('base_url')
    if cfg_url and str(cfg_url).strip().startswith("http"):
        return str(cfg_url).strip().rstrip("/")
    if os.path.exists(SITE_CONFIG_FILE):
        try:
            with open(SITE_CONFIG_FILE, 'r', encoding='utf-8') as f:
                latest = json.load(f).get("latest_url")
                if latest and str(latest).strip().startswith("http"):
                    return str(latest).strip().rstrip("/")
        except Exception:
            pass
    return DEFAULT_WEBTOON_BASE_URL


def resolve_image_url(img_url: str, base_url: str | None = None) -> str:
    """전체 URL은 그대로 사용하고, 상대경로('/...')일 때만 기준 도메인을 결합합니다."""
    u = str(img_url or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    b = (base_url or get_active_base_url()).rstrip("/")
    if not u.startswith("/"):
        u = "/" + u
    return urljoin(b + "/", u.lstrip("/"))


def _ensure_episode_columns(con):
    """기존 EPISODES 테이블에 누락된 컬럼이 있으면 추가하고 IS_ADULT 값을 동기화합니다."""
    cols = {
        row["name"].upper()
        for row in con.execute("PRAGMA table_info(EPISODES)").fetchall()
    }
    if "TOON_IMG_CHANGE_COUNT" not in cols:
        con.execute("ALTER TABLE EPISODES ADD COLUMN TOON_IMG_CHANGE_COUNT INTEGER DEFAULT 0")
    if "WT_DAY" not in cols:
        con.execute("ALTER TABLE EPISODES ADD COLUMN WT_DAY INTEGER")
    if "IS_ADULT" not in cols:
        con.execute("ALTER TABLE EPISODES ADD COLUMN IS_ADULT INTEGER DEFAULT 0")
        con.execute(
            "UPDATE EPISODES SET IS_ADULT = CASE WHEN LOWER(COALESCE(EP_TYPE, '')) = 'adult' THEN 1 ELSE 0 END"
        )


def _ensure_trap_skip_columns(con):
    """기존 TRAP_SKIP 테이블에 IS_ADULT 컬럼이 있으면 동기화합니다."""
    cols = {
        row["name"].upper()
        for row in con.execute("PRAGMA table_info(TRAP_SKIP)").fetchall()
    }
    if "IS_ADULT" not in cols:
        con.execute("ALTER TABLE TRAP_SKIP ADD COLUMN IS_ADULT INTEGER DEFAULT 0")
        con.execute(
            "UPDATE TRAP_SKIP SET IS_ADULT = CASE WHEN LOWER(COALESCE(GBUN, '')) = 'adult' THEN 1 ELSE 0 END"
        )


def get_list_db():
    con = sqlite3.connect(LIST_DB, timeout=300)
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE IF NOT EXISTS TOON (TITLE TEXT, SUBTITLE TEXT, WEBTOON_IMAGE TEXT, WEBTOON_IMAGE_NUMBER INTEGER, TOTAL_COUNT INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS TOON_NORMAL (TITLE TEXT, SUBTITLE TEXT, WEBTOON_IMAGE TEXT, WEBTOON_IMAGE_NUMBER INTEGER, TOTAL_COUNT INTEGER)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS SERIES_META ("
        "SERIES_KEY TEXT PRIMARY KEY, TITLE TEXT NOT NULL, AUTHOR TEXT, SYNOPSIS TEXT, "
        "THUMB_URL TEXT, CANONICAL_URL TEXT, TOTAL_EPISODES_RAW TEXT, TOTAL_COUNT INTEGER, "
        "IS_ADULT INTEGER DEFAULT 0, UPDATED_AT TEXT)"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS EPISODES ("
        "EP_TYPE TEXT NOT NULL, SERIES_KEY TEXT NOT NULL, TITLE TEXT NOT NULL, SUBTITLE TEXT NOT NULL, "
        "SITE TEXT DEFAULT 'WEB', EP_URL TEXT, IMAGES_JSON TEXT, IMG_COUNT INTEGER DEFAULT 0, "
        "TOON_IMG_CHANGE_COUNT INTEGER DEFAULT 0, WT_DAY INTEGER, IS_ADULT INTEGER DEFAULT 0, "
        "COMPLETE TEXT DEFAULT 'False', UPDATED_AT TEXT, "
        "PRIMARY KEY (EP_TYPE, SERIES_KEY, SUBTITLE))"
    )
    _ensure_episode_columns(con)
    con.execute(
        "CREATE TABLE IF NOT EXISTS EPISODE_PARTS ("
        "EP_TYPE TEXT NOT NULL, SERIES_KEY TEXT NOT NULL, TITLE TEXT NOT NULL, SUBTITLE TEXT NOT NULL, "
        "PART_NO INTEGER NOT NULL, TOTAL_PARTS INTEGER NOT NULL, IMAGES_JSON TEXT NOT NULL, UPDATED_AT TEXT, "
        "PRIMARY KEY (EP_TYPE, SERIES_KEY, SUBTITLE, PART_NO))"
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS MSG_CHUNKS ("
        "CHUNK_ID TEXT NOT NULL, PART_IDX INTEGER NOT NULL, TOTAL_CHUNKS INTEGER NOT NULL, "
        "SLICE_TEXT TEXT NOT NULL, CREATED_AT TEXT, "
        "PRIMARY KEY (CHUNK_ID, PART_IDX))"
    )
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def get_status_db():
    con = sqlite3.connect(STATUS_DB, timeout=300)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS STATUS (TITLE TEXT, SUBTITLE TEXT, COMPLETE TEXT, PRIMARY KEY(TITLE, SUBTITLE))")
    con.execute("CREATE TABLE IF NOT EXISTS CONFIG (KEY TEXT PRIMARY KEY, VALUE TEXT)")
    con.execute(
        "CREATE TABLE IF NOT EXISTS TRAP_SKIP ("
        "GBUN TEXT NOT NULL, TITLE TEXT NOT NULL, SUBTITLE TEXT NOT NULL, "
        "BLOCKED_CHG_COUNT INTEGER NOT NULL DEFAULT 0, IS_ADULT INTEGER DEFAULT 0, UPDATED_AT TEXT, "
        "PRIMARY KEY(GBUN, TITLE, SUBTITLE))"
    )
    _ensure_trap_skip_columns(con)
    return con


def _clear_trap_skip(ep_type: str, title: str, subtitle: str):
    """회차가 갱신/재시도될 때 TRAP_SKIP에서 해당 (GBUN, TITLE, SUBTITLE) 항목을 제거하고 JSON을 갱신합니다."""
    try:
        with get_status_db() as con_t:
            con_t.execute(
                "DELETE FROM TRAP_SKIP WHERE GBUN = ? AND TITLE = ? AND SUBTITLE = ?",
                (ep_type, title, subtitle),
            )
            con_t.commit()
        export_trap_skip_to_json()
    except Exception as e:
        logger.warning(f"TRAP_SKIP 삭제 실패 ({ep_type} / {title} / {subtitle}): {e}")


def get_config(key):
    try:
        with get_status_db() as con:
            cur = con.cursor()
            cur.execute("SELECT VALUE FROM CONFIG WHERE KEY = ?", (key,))
            row = cur.fetchone()
            return row['VALUE'] if row else None
    except Exception as e:
        logger.error(f"설정값 로드 오류 ({key}): {e}")
        return None


def set_config(key, value):
    with get_status_db() as con:
        con.execute("INSERT OR REPLACE INTO CONFIG (KEY, VALUE) VALUES (?, ?)", (key, str(value)))
        con.commit()


def _parse_positive_int(raw_val, default: int, min_val: int = 1, max_val: int = 20) -> int:
    try:
        n = int(str(raw_val).strip())
        return max(min_val, min(n, max_val))
    except Exception:
        return default


def get_retry_configs() -> tuple[int, int]:
    """CONFIG 테이블에서 max_attempts(기본 3), max_retries(기본 3)를 읽어옵니다."""
    max_attempts = _parse_positive_int(get_config('max_attempts'), default=3, min_val=1, max_val=20)
    max_retries = _parse_positive_int(get_config('max_retries'), default=3, min_val=1, max_val=10)
    return max_attempts, max_retries


def normalize_proxy_url(raw_url: str | None) -> str:
    """http/https 프록시 URL을 정규화합니다. 비어 있으면 빈 문자열을 반환합니다."""
    u = str(raw_url or "").strip()
    if not u:
        return ""
    if u.startswith("http://") or u.startswith("https://"):
        return u
    return f"http://{u}"


def get_proxy_dict(raw_url: str | None = None) -> dict[str, str] | None:
    """다운로드 클라이언트에 넘길 proxies 딕셔너리를 반환합니다."""
    proxy = normalize_proxy_url(raw_url if raw_url is not None else get_config('proxy_url'))
    if not proxy:
        return None
    return {"http": proxy, "https": proxy}


def load_cookies_from_file(cookie_file: str = COOKIE_FILE) -> list[dict]:
    """/data/db/webtoon_cookies.json에서 만료되지 않은 쿠키 목록을 읽어옵니다."""
    if not cookie_file or not os.path.exists(cookie_file):
        return []
    try:
        with open(cookie_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list):
            return []
        now_ts = int(time.time())
        valid = []
        for c in data:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            value = str(c.get("value") or "")
            domain = str(c.get("domain") or "").strip()
            path = str(c.get("path") or "/").strip() or "/"
            expires = c.get("expires")
            if not name or not domain:
                continue
            if isinstance(expires, (int, float)) and expires > 0 and expires < now_ts:
                continue
            valid.append({
                "name": name,
                "value": value,
                "domain": domain,
                "path": path,
                "expires": int(expires) if isinstance(expires, (int, float)) and expires > 0 else None,
            })
        return valid
    except Exception as e:
        logger.warning(f"쿠키 파일 로드 실패 ({cookie_file}): {e}")
        return []


def apply_cookies_to_sessions(http_client, fallback_session: requests.Session, cookies: list[dict]):
    """불러온 쿠키를 curl_cffi 세션과 requests 폴백 세션에 모두 주입합니다."""
    if not cookies:
        return
    for c in cookies:
        name = c["name"]
        value = c["value"]
        domain = c["domain"]
        path = c.get("path") or "/"
        try:
            fallback_session.cookies.set(name, value, domain=domain, path=path)
        except Exception:
            pass
        if http_client is not None:
            try:
                http_client.cookies.set(name, value, domain=domain, path=path)
            except Exception:
                pass


def _extract_cookies_from_session(sess) -> list[dict]:
    """세션 객체(curl_cffi / requests)에서 쿠키 정보를 딕셔너리 리스트로 추출합니다."""
    extracted = []
    if sess is None:
        return extracted
    jar = getattr(sess.cookies, "jar", sess.cookies)
    try:
        for c in jar:
            name = getattr(c, "name", None)
            value = getattr(c, "value", None)
            domain = getattr(c, "domain", None)
            path = getattr(c, "path", "/") or "/"
            expires = getattr(c, "expires", None)
            if name and domain:
                extracted.append({
                    "name": str(name),
                    "value": str(value or ""),
                    "domain": str(domain),
                    "path": str(path),
                    "expires": int(expires) if isinstance(expires, (int, float)) and expires > 0 else None,
                })
    except Exception:
        pass
    return extracted


def save_cookies_to_file(http_client, fallback_session: requests.Session, cookie_file: str = COOKIE_FILE):
    """두 세션의 쿠키를 기존 파일과 병합한 뒤 /data/db/webtoon_cookies.json에 원자적으로 저장합니다."""
    try:
        merged: dict[tuple[str, str, str], dict] = {}
        now_ts = int(time.time())

        for source in (
            load_cookies_from_file(cookie_file),
            _extract_cookies_from_session(fallback_session),
            _extract_cookies_from_session(http_client),
        ):
            for c in source:
                expires = c.get("expires")
                if isinstance(expires, (int, float)) and expires > 0 and expires < now_ts:
                    continue
                key = (c["domain"], c.get("path") or "/", c["name"])
                merged[key] = c

        if not merged:
            return

        parent_dir = os.path.dirname(cookie_file)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        tmp_path = cookie_file + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(list(merged.values()), f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, cookie_file)
    except Exception as e:
        logger.warning(f"쿠키 파일 저장 실패 ({cookie_file}): {e}")


def _build_fallback_requests_session(proxies: dict | None) -> requests.Session:
    """내부 자동 재시도를 끈 requests 폴백 세션을 생성합니다."""
    sess = requests.Session()
    adapter = HTTPAdapter(max_retries=0)
    sess.mount("http://", adapter)
    sess.mount("https://", adapter)
    if proxies:
        sess.proxies.update(proxies)
    return sess


def _is_ssl_abort_error(err_msg: str) -> bool:
    """curl: (35) 및 SSL/TLS 핸드셰이크 종료/리셋 계열 에러인지 판별합니다."""
    err_lower = str(err_msg or "").lower()
    return (
        "curl: (35)" in err_lower
        or "ssl_connect" in err_lower
        or "ssl_error_syscall" in err_lower
        or "connection closed abruptly" in err_lower
        or "connection reset by peer" in err_lower
        or "recv failure" in err_lower
        or "unexpected_eof_while_reading" in err_lower
        or "ssleoferror" in err_lower
        or "eof occurred in violation of protocol" in err_lower
    )


def _sanitize_header_referer(referer_url: str | None, fallback_base_url: str) -> str:
    """HTTP 헤더 직렬화 오류(latin-1)를 막기 위해 Referer를 ASCII/퍼센트 인코딩으로 정규화합니다."""
    fallback = (fallback_base_url or DEFAULT_WEBTOON_BASE_URL).rstrip("/") + "/"
    raw = str(referer_url or "").strip()
    if not raw.startswith("http"):
        return fallback
    try:
        parts = urlsplit(raw)
        safe_path = quote(parts.path, safe="/%:@!$&'()*+,;=-._~")
        safe_query = quote(parts.query, safe="=&%:@!$&'()*+,;=-._~/?")
        candidate = urlunsplit((parts.scheme, parts.netloc, safe_path, safe_query, ""))
        candidate.encode("latin-1")
        return candidate
    except Exception:
        return fallback


def _fetch_image_with_fallback(
    http_client,
    fallback_session: requests.Session,
    img_url: str,
    base_url: str,
    attempt: int,
    referer_url: str | None = None,
):
    """
    확인된 impersonate 프로필을 순환하며 이미지를 요청하고,
    SSL/TLS 연결 종료 시 IPv4 고정 requests 폴백 세션으로 1회 재시도합니다.
    """
    headers = dict(DEFAULT_HEADERS)
    headers["Referer"] = _sanitize_header_referer(referer_url, base_url)
    profile = IMPERSONATE_PROFILES[attempt % len(IMPERSONATE_PROFILES)]

    if HAS_CURL_CFFI and http_client is not None:
        try:
            return http_client.get(
                img_url,
                headers=headers,
                impersonate=profile,
                timeout=20,
            )
        except Exception as e:
            if not _is_ssl_abort_error(str(e)):
                raise
            return fallback_session.get(img_url, headers=headers, timeout=20)

    return fallback_session.get(img_url, headers=headers, timeout=20)


def _parse_change_count(raw_val) -> int | None:
    """TOON_IMG_CHANGE_COUNT 값을 정수로 파싱합니다. 없으면 None을 반환합니다."""
    if raw_val is None or raw_val == "":
        return None
    try:
        return int(raw_val)
    except (ValueError, TypeError):
        return None


def _sync_flat_rows(con, ep_type: str, title: str, subtitle: str, images: list[dict]):
    """기존 down() / 화면 쿼리 호환을 위해 TOON / TOON_NORMAL 행도 함께 동기화합니다."""
    target_table = "TOON" if ep_type == "adult" else "TOON_NORMAL"
    total_img_count = len(images)
    con.execute(f"DELETE FROM {target_table} WHERE TITLE=? AND SUBTITLE=?", (title, subtitle))
    for idx, item in enumerate(images, start=1):
        raw_num = str(item.get("num", idx)).strip()
        m_num = re.search(r"(\d+)", raw_num)
        img_num = int(m_num.group(1)) if m_num else idx
        src = str(item.get("src") or "").strip()
        if not src:
            continue
        con.execute(
            f"""
            INSERT INTO {target_table}
            (TITLE, SUBTITLE, WEBTOON_IMAGE, WEBTOON_IMAGE_NUMBER, TOTAL_COUNT)
            VALUES (?, ?, ?, ?, ?)
            """,
            (title, subtitle, src, img_num, total_img_count),
        )


def _upsert_episode_record(
    con,
    ep_type: str,
    series_key: str,
    title: str,
    subtitle: str,
    images: list[dict],
    ep_url: str | None = None,
    site: str = "WEB",
    now_str: str | None = None,
    toon_img_change_count: int | None = None,
    wt_day: int | None = None,
    is_adult: int | None = None,
) -> tuple[bool, int]:
    """
    DATA_Z 기준 회차(EPISODES)를 저장/갱신하고 평탄화 테이블도 동기화합니다.
    반환: (updated, img_count)
    """
    parsed_day = _parse_wt_day(wt_day)
    if parsed_day is None:
        log_and_print(f"      ⏭️ [{ep_type}] {title} > {subtitle} 저장 스킵 (wt_day 없음)")
        return False, 0

    adult_flag = _parse_is_adult(is_adult, ep_type)
    normalized_type = "adult" if adult_flag == 1 else "normal"

    ts = now_str or datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    normalized_imgs = []
    seen_nums = set()

    for idx, item in enumerate(images, start=1):
        if isinstance(item, dict):
            src = str(item.get("src") or "").strip()
            raw_num = str(item.get("num") if item.get("num") is not None else idx).strip()
        else:
            src = str(item or "").strip()
            raw_num = str(idx)
        if not src:
            continue
        m_num = re.search(r"(\d+)", raw_num)
        num_int = int(m_num.group(1)) if m_num else idx
        if num_int in seen_nums:
            continue
        seen_nums.add(num_int)
        normalized_imgs.append({
            "num": f"{num_int:03d}",
            "src": src,
        })

    normalized_imgs.sort(key=lambda x: int(re.search(r"(\d+)", str(x["num"])).group(1)))
    img_count = len(normalized_imgs)
    images_json = json.dumps(normalized_imgs, ensure_ascii=False)

    existing_row = con.execute(
        "SELECT TOON_IMG_CHANGE_COUNT, COMPLETE FROM EPISODES "
        "WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?",
        (normalized_type, series_key, subtitle),
    ).fetchone()
    existing_count = _parse_change_count(existing_row["TOON_IMG_CHANGE_COUNT"]) if existing_row else 0
    existing_complete = str(existing_row["COMPLETE"] or "").strip() if existing_row else "False"
    effective_change_count = (
        toon_img_change_count
        if toon_img_change_count is not None
        else (existing_count if existing_count is not None else 0)
    )
    keep_complete = "True" if existing_complete == "True" else "False"

    con.execute(
        """
        INSERT INTO EPISODES (
            EP_TYPE, SERIES_KEY, TITLE, SUBTITLE, SITE, EP_URL,
            IMAGES_JSON, IMG_COUNT, TOON_IMG_CHANGE_COUNT, WT_DAY, IS_ADULT, COMPLETE, UPDATED_AT
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(EP_TYPE, SERIES_KEY, SUBTITLE) DO UPDATE SET
            TITLE = EXCLUDED.TITLE,
            SITE = COALESCE(EXCLUDED.SITE, EPISODES.SITE),
            EP_URL = COALESCE(EXCLUDED.EP_URL, EPISODES.EP_URL),
            IMAGES_JSON = EXCLUDED.IMAGES_JSON,
            IMG_COUNT = EXCLUDED.IMG_COUNT,
            TOON_IMG_CHANGE_COUNT = MAX(COALESCE(EPISODES.TOON_IMG_CHANGE_COUNT, 0), COALESCE(EXCLUDED.TOON_IMG_CHANGE_COUNT, 0)),
            WT_DAY = CASE
                WHEN EXCLUDED.WT_DAY IS NOT NULL THEN EXCLUDED.WT_DAY
                ELSE EPISODES.WT_DAY
            END,
            IS_ADULT = EXCLUDED.IS_ADULT,
            COMPLETE = CASE
                WHEN EPISODES.COMPLETE = 'True' THEN 'True'
                ELSE 'False'
            END,
            UPDATED_AT = EXCLUDED.UPDATED_AT
        """,
        (
            normalized_type,
            series_key,
            title,
            subtitle,
            site,
            ep_url,
            images_json,
            img_count,
            effective_change_count,
            parsed_day,
            adult_flag,
            keep_complete,
            ts,
        ),
    )
    _sync_flat_rows(con, normalized_type, title, subtitle, normalized_imgs)
    return True, img_count


# --- [2. DB 최적화 엔진] ---
def db_optimize():
    logger.info("========================================")
    logger.info("[최적화] 데이터 정비 및 인덱스 최적화 가동")
    logger.info("========================================")
    try:
        with get_list_db() as con:
            for table in ['TOON', 'TOON_NORMAL']:
                cur = con.cursor()
                cur.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
                if not cur.fetchone():
                    continue

                con.execute(f"DELETE FROM {table} WHERE rowid NOT IN (SELECT MIN(rowid) FROM {table} GROUP BY TITLE, SUBTITLE, WEBTOON_IMAGE_NUMBER)")
                con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS uidx_{table} ON {table} (TITLE, SUBTITLE, WEBTOON_IMAGE_NUMBER)")

                con.execute("DROP TABLE IF EXISTS temp_counts")
                con.execute(f"CREATE TEMPORARY TABLE temp_counts AS SELECT TITLE, SUBTITLE, COUNT(*) as cnt FROM {table} GROUP BY TITLE, SUBTITLE")
                con.execute(f"UPDATE {table} SET TOTAL_COUNT = (SELECT cnt FROM temp_counts WHERE temp_counts.TITLE = {table}.TITLE AND temp_counts.SUBTITLE = {table}.SUBTITLE) WHERE TOTAL_COUNT = 0 OR TOTAL_COUNT IS NULL")
                con.commit()
                logger.info(f" -> [{table}] 최적화 및 보정 완료")

        for db_path in [LIST_DB, STATUS_DB]:
            with sqlite3.connect(db_path) as con:
                con.execute("VACUUM")
        logger.info("[완료] 모든 최적화 작업 종료")
    except Exception as e:
        logger.error(f"!!! 최적화 오류: {e}")


def decode_data_z_message(msg_text: str) -> dict:
    """DATA_Z:<base64> 문자열을 압축 해제해 페이로드 딕셔너리로 복원합니다."""
    encoded_data = msg_text.split("DATA_Z:", 1)[1].strip()
    missing_pad = len(encoded_data) % 4
    if missing_pad:
        encoded_data += "=" * (4 - missing_pad)
    raw_bytes = base64.b64decode(encoded_data)
    json_str = zlib.decompress(raw_bytes).decode("utf-8")
    return json.loads(json_str)


def process_chunk_message(msg_text: str) -> str | None:
    """
    DATA_Z_CHUNK:<chunk_id>:<idx>/<total>:<slice_text> 포맷을 저장하고,
    모든 청크가 모이면 합쳐진 DATA_Z:... 문자열을 반환합니다.
    """
    m = re.match(r"^DATA_Z_CHUNK:([0-9a-fA-F]+):(\d+)/(\d+):(.*)$", msg_text, re.DOTALL)
    if not m:
        log_and_print("   ❌ 잘못된 DATA_Z_CHUNK 포맷 스킵", "warning")
        return None

    chunk_id = m.group(1)
    part_idx = int(m.group(2))
    total_chunks = int(m.group(3))
    slice_text = m.group(4)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    with get_list_db() as con:
        con.execute(
            """
            INSERT INTO MSG_CHUNKS (CHUNK_ID, PART_IDX, TOTAL_CHUNKS, SLICE_TEXT, CREATED_AT)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(CHUNK_ID, PART_IDX) DO UPDATE SET
                TOTAL_CHUNKS = EXCLUDED.TOTAL_CHUNKS,
                SLICE_TEXT = EXCLUDED.SLICE_TEXT,
                CREATED_AT = EXCLUDED.CREATED_AT
            """,
            (chunk_id, part_idx, total_chunks, slice_text, now_str),
        )
        rows = con.execute(
            "SELECT PART_IDX, SLICE_TEXT FROM MSG_CHUNKS WHERE CHUNK_ID = ? ORDER BY PART_IDX ASC",
            (chunk_id,),
        ).fetchall()

        if len(rows) < total_chunks:
            con.commit()
            log_and_print(f"      🧩 청크 대기 중 [{chunk_id}] ({len(rows)}/{total_chunks} 수신)")
            return None

        reassembled = "".join(r["SLICE_TEXT"] for r in rows)
        con.execute("DELETE FROM MSG_CHUNKS WHERE CHUNK_ID = ?", (chunk_id,))
        con.commit()
        log_and_print(f"      🧩 청크 조립 완료 [{chunk_id}] (총 {total_chunks}개, 길이={len(reassembled)})")
        return reassembled


def tel_send_message(dummy=None):
    """봇 API를 사용하여 텔레그램 채널의 압축 데이터를 수신하고 병합된 미완료 회차를 다운로드 큐에 전달 (직접 연결)"""
    _ensure_instant_worker_started()
    log_and_print("=== 텔레그램 데이터 동기화 엔진 가동 ===")

    token = sync_bot_token_between_file_and_db()
    if not token:
        log_and_print("!!! [중단] 봇 토큰이 설정되지 않았습니다. (bot_token.json 또는 DB CONFIG 확인)", "error")
        return

    last_id = get_config('last_telegram_update_id')
    last_id = int(last_id) if last_id else 0
    log_and_print(f">> 현재 기준 Update ID: {last_id}")

    url = f"https://api.telegram.org/bot{token}/getUpdates"
    params = {"offset": last_id + 1, "timeout": 20}

    try:
        res = requests.get(url, params=params, timeout=25)
        data = res.json()

        if not data.get("ok"):
            log_and_print(f"!!! API 오류: {data.get('description')}", "error")
            return

        updates = data.get("result", [])
        if not updates:
            log_and_print(">> 새로운 데이터가 없습니다.")
            return

        log_and_print(f">> 수신된 패키지: {len(updates)}개 발견")
        new_last_id = last_id

        for idx, update in enumerate(updates, 1):
            msg_obj = update.get("channel_post") or update.get("message")
            if not msg_obj:
                continue

            msg_text = msg_obj.get("text", "")
            update_id = update["update_id"]

            if msg_text.startswith("DATA_Z_CHUNK:"):
                log_and_print(f"   [{idx}/{len(updates)}] 분할 압축 데이터(DATA_Z_CHUNK) 처리... (ID: {update_id})")
                full_data_z = process_chunk_message(msg_text)
                if full_data_z and full_data_z.startswith("DATA_Z:"):
                    decode_and_save_to_db(full_data_z)
            elif msg_text.startswith("DATA_Z:"):
                log_and_print(f"   [{idx}/{len(updates)}] 압축 데이터(DATA_Z) 해독 시작... (ID: {update_id})")
                decode_and_save_to_db(msg_text)
            else:
                log_and_print(f"   [{idx}/{len(updates)}] 일반 메시지 스킵 (ID: {update_id})")

            if update_id > new_last_id:
                new_last_id = update_id

        if new_last_id > last_id:
            set_config('last_telegram_update_id', new_last_id)
            log_and_print(f"🚀 동기화 완료: 기준점 갱신 ({new_last_id})")

    except Exception as e:
        log_and_print(f"!!! 수신 엔진 치명적 오류: {e}", "error")


def decode_and_save_to_db(msg_text: str):
    """
    DATA_Z 페이로드를 해독해 EPISODES(JSON) 및 SERIES_META에 저장합니다.
    변경 카운트 미증가나 이전 트랩 이력이 있어도 미완료 회차라면 병합 후 즉시 다운로드 큐에 적재합니다.
    """
    try:
        payload = decode_data_z_message(msg_text)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if isinstance(payload, list):
            log_and_print("   ⏭️ 구형(list) DATA_Z 패키지는 wt_day가 없어 처리하지 않고 스킵합니다.")
            return False

        if not isinstance(payload, dict):
            log_and_print(f"   ❌ 지원하지 않는 DATA_Z 타입: {type(payload).__name__}", "warning")
            return False

        ep_type = str(payload.get("type") or "normal").strip().lower()
        raw_adult = payload.get("is_adult") if "is_adult" in payload else None
        is_adult = _parse_is_adult(raw_adult, fallback_ep_type=ep_type)
        ep_type = "adult" if is_adult == 1 else "normal"

        series_info = payload.get("series") or {}
        episode_info = payload.get("episode") or {}

        raw_wt_day = (
            episode_info.get("wt_day")
            if "wt_day" in episode_info
            else payload.get("wt_day")
        )
        incoming_wt_day = _parse_wt_day(raw_wt_day)
        if incoming_wt_day is None:
            log_and_print(
                f"   ⏭️ [{ep_type}] {series_info.get('title', 'unknown')} > "
                f"{episode_info.get('subtitle', 'unknown')} 스킵 (wt_day 없음)"
            )
            return False

        title = str(series_info.get("title") or "").strip()
        series_key = str(series_info.get("series_key") or series_info.get("canonical_url") or f"/{title}").strip()
        subtitle = format_subtitle(str(episode_info.get("subtitle") or "").strip())
        ep_url = episode_info.get("ep_url")
        part_no = int(episode_info.get("part") or 1)
        total_parts = int(episode_info.get("total_parts") or 1)
        part_images = episode_info.get("images") or []

        raw_chg = (
            episode_info.get("toon_img_change_count")
            if "toon_img_change_count" in episode_info
            else payload.get("toon_img_change_count")
        )
        incoming_change_count = _parse_change_count(raw_chg)

        if not title or not subtitle:
            log_and_print("   ❌ 필수 필드(title/subtitle) 누락으로 스킵", "warning")
            return False

        with get_list_db() as con:
            con.execute(
                """
                INSERT INTO SERIES_META (
                    SERIES_KEY, TITLE, AUTHOR, SYNOPSIS, THUMB_URL,
                    CANONICAL_URL, TOTAL_EPISODES_RAW, TOTAL_COUNT, IS_ADULT, UPDATED_AT
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(SERIES_KEY) DO UPDATE SET
                    TITLE = EXCLUDED.TITLE,
                    AUTHOR = COALESCE(EXCLUDED.AUTHOR, SERIES_META.AUTHOR),
                    SYNOPSIS = COALESCE(EXCLUDED.SYNOPSIS, SERIES_META.SYNOPSIS),
                    THUMB_URL = COALESCE(EXCLUDED.THUMB_URL, SERIES_META.THUMB_URL),
                    CANONICAL_URL = COALESCE(EXCLUDED.CANONICAL_URL, SERIES_META.CANONICAL_URL),
                    TOTAL_EPISODES_RAW = COALESCE(EXCLUDED.TOTAL_EPISODES_RAW, SERIES_META.TOTAL_EPISODES_RAW),
                    TOTAL_COUNT = COALESCE(EXCLUDED.TOTAL_COUNT, SERIES_META.TOTAL_COUNT),
                    IS_ADULT = EXCLUDED.IS_ADULT,
                    UPDATED_AT = EXCLUDED.UPDATED_AT
                """,
                (
                    series_key,
                    title,
                    series_info.get("author"),
                    series_info.get("synopsis"),
                    series_info.get("thumb_url"),
                    series_info.get("canonical_url") or series_key,
                    series_info.get("total_episodes"),
                    series_info.get("total_count"),
                    is_adult,
                    now_str,
                ),
            )

            con.execute(
                """
                INSERT INTO EPISODE_PARTS (
                    EP_TYPE, SERIES_KEY, TITLE, SUBTITLE, PART_NO, TOTAL_PARTS, IMAGES_JSON, UPDATED_AT
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(EP_TYPE, SERIES_KEY, SUBTITLE, PART_NO) DO UPDATE SET
                    TITLE = EXCLUDED.TITLE,
                    TOTAL_PARTS = EXCLUDED.TOTAL_PARTS,
                    IMAGES_JSON = EXCLUDED.IMAGES_JSON,
                    UPDATED_AT = EXCLUDED.UPDATED_AT
                """,
                (
                    ep_type,
                    series_key,
                    title,
                    subtitle,
                    part_no,
                    total_parts,
                    json.dumps(part_images, ensure_ascii=False),
                    now_str,
                ),
            )

            part_rows = con.execute(
                """
                SELECT PART_NO, TOTAL_PARTS, IMAGES_JSON
                FROM EPISODE_PARTS
                WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?
                ORDER BY PART_NO ASC
                """,
                (ep_type, series_key, subtitle),
            ).fetchall()

            expected_total = max([total_parts] + [int(r["TOTAL_PARTS"] or 1) for r in part_rows])
            received_part_nums = {int(r["PART_NO"]) for r in part_rows}

            if len(received_part_nums) < expected_total:
                con.commit()
                log_and_print(
                    f"      ⏳ [{ep_type}] {title} > {subtitle} 파트 수신 중 "
                    f"({len(received_part_nums)}/{expected_total}, wt_day={incoming_wt_day}, is_adult={is_adult})"
                )
                return True

            merged_images = []
            seen_nums = set()
            for r in part_rows:
                imgs = json.loads(r["IMAGES_JSON"]) if r["IMAGES_JSON"] else []
                for idx_in_part, item in enumerate(imgs, start=1):
                    raw_src = str((item.get("src") if isinstance(item, dict) else item) or "").strip()
                    if not raw_src:
                        continue
                    raw_num = item.get("num") if isinstance(item, dict) else (len(merged_images) + idx_in_part)
                    m_num = re.search(r"(\d+)", str(raw_num or ""))
                    img_num = int(m_num.group(1)) if m_num else (len(merged_images) + 1)
                    if img_num in seen_nums:
                        continue
                    seen_nums.add(img_num)
                    merged_images.append({"num": f"{img_num:03d}", "src": raw_src})

            merged_images.sort(key=lambda x: int(x["num"]))
            total_img_count = len(merged_images)

            if total_img_count == 0:
                con.commit()
                log_and_print(f"      ⚠️ [{ep_type}] {title} > {subtitle} 이미지 목록이 비어 있음", "warning")
                return False

            updated, saved_count = _upsert_episode_record(
                con=con,
                ep_type=ep_type,
                series_key=series_key,
                title=title,
                subtitle=subtitle,
                images=merged_images,
                ep_url=ep_url,
                site="WEB",
                now_str=now_str,
                toon_img_change_count=incoming_change_count,
                wt_day=incoming_wt_day,
                is_adult=is_adult,
            )

            con.execute(
                "DELETE FROM EPISODE_PARTS WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?",
                (ep_type, series_key, subtitle),
            )
            con.commit()

        if updated:
            log_and_print(
                f"      ✨ [{ep_type}] {title} > {subtitle} 병합 저장 완료 "
                f"({saved_count}/{total_img_count}장, {expected_total}파트, wt_day={incoming_wt_day}, is_adult={is_adult}, chg={incoming_change_count})"
            )
            enqueue_merged_episode_download(is_adult=is_adult, title=title, subtitle=subtitle)
        return True

    except Exception as e:
        log_and_print(f"   ❌ 데이터 해독 패키지 처리 실패: {e}", "error")
        return False


def sanitize_filename(name):
    name = re.sub(r'[\[\]]', '', name)
    name = re.sub(r'[\\/*?:"<>|]', "_", name)
    return re.sub(r'\s+', ' ', name).strip()


def format_subtitle(sub):
    match = re.search(r'(\d+)', sub)
    if match:
        number = match.group(1)
        return sub.replace(number, f"{int(number):03d}")
    return sub


def build_comic_info_xml(
    con_l,
    gbun: str,
    series_key: str | None,
    raw_title: str,
    formatted_sub: str,
    page_count: int,
    is_adult: int | None = None,
) -> bytes:
    """SERIES_META 및 EPISODES 정보를 바탕으로 Kavita 호환 ComicInfo.xml 바이트를 생성합니다."""
    meta_row = None
    if series_key:
        meta_row = con_l.execute(
            "SELECT * FROM SERIES_META WHERE SERIES_KEY = ?",
            (series_key,),
        ).fetchone()
    if not meta_row:
        meta_row = con_l.execute(
            "SELECT * FROM SERIES_META WHERE TITLE = ? ORDER BY UPDATED_AT DESC LIMIT 1",
            (raw_title,),
        ).fetchone()

    series_title = str((meta_row["TITLE"] if meta_row and meta_row["TITLE"] else raw_title) or "").strip()
    writer = str((meta_row["AUTHOR"] if meta_row and meta_row["AUTHOR"] else "") or "").strip()
    summary = str((meta_row["SYNOPSIS"] if meta_row and meta_row["SYNOPSIS"] else "") or "").strip()
    total_count = meta_row["TOTAL_COUNT"] if meta_row and meta_row["TOTAL_COUNT"] is not None else None

    if is_adult is not None:
        adult_flag = _parse_is_adult(is_adult, gbun)
    elif meta_row and "IS_ADULT" in meta_row.keys() and meta_row["IS_ADULT"] is not None:
        adult_flag = _parse_is_adult(meta_row["IS_ADULT"], gbun)
    else:
        adult_flag = 1 if str(gbun).strip().lower() == "adult" else 0

    m_num = re.search(r"(\d+)", str(formatted_sub or ""))
    ep_number_str = str(int(m_num.group(1))) if m_num else ""

    root = Element("ComicInfo")

    def add_tag(tag_name: str, val):
        if val is not None and str(val).strip() != "":
            el = SubElement(root, tag_name)
            el.text = str(val).strip()

    add_tag("Series", series_title)
    add_tag("Title", formatted_sub)
    add_tag("Number", ep_number_str)
    add_tag("Count", int(total_count) if total_count is not None and int(total_count) > 0 else None)
    add_tag("Writer", writer)
    add_tag("Summary", summary)
    add_tag("PageCount", int(page_count))
    add_tag("Manga", "Yes")
    add_tag("AgeRating", "Adults Only 18+" if adult_flag == 1 else "Everyone")

    return tostring(root, encoding="utf-8", xml_declaration=True)


def _load_download_tasks(
    con_l,
    gbun: str,
    title_filter: str | None,
    sub_filter: str | None,
    today_only: bool = True,
):
    """
    미완료 회차를 gbun('all' | 'normal' | 'adult')의 IS_ADULT 조건 및
    TOON_IMG_CHANGE_COUNT 내림차순으로 한 번에 조회해 반환합니다.
    항목 형태: (series_key, raw_title, raw_sub, img_list, change_count, wt_day, is_adult)
    """
    con_l.execute(f"ATTACH DATABASE '{STATUS_DB}' AS s_db")
    tasks = []
    today_wt_day = get_today_wt_day(sunday_is_zero=True)
    _, allowed_adult_flags, _ = _resolve_gbun_filter(gbun)

    try:
        adult_placeholders = ",".join("?" for _ in allowed_adult_flags)
        ep_query = (
            "SELECT e.EP_TYPE, e.SERIES_KEY, e.TITLE, e.SUBTITLE, e.IMAGES_JSON, e.IMG_COUNT, "
            "COALESCE(e.TOON_IMG_CHANGE_COUNT, 0) AS CHG_CNT, e.WT_DAY, "
            "COALESCE(e.IS_ADULT, CASE WHEN LOWER(COALESCE(e.EP_TYPE, '')) = 'adult' THEN 1 ELSE 0 END) AS EFF_IS_ADULT "
            "FROM EPISODES e "
            "LEFT JOIN s_db.STATUS s ON e.TITLE = s.TITLE AND e.SUBTITLE = s.SUBTITLE "
            f"WHERE COALESCE(e.IS_ADULT, CASE WHEN LOWER(COALESCE(e.EP_TYPE, '')) = 'adult' THEN 1 ELSE 0 END) IN ({adult_placeholders}) "
            "AND (s.COMPLETE IS NULL OR s.COMPLETE != 'True') AND e.IMG_COUNT > 0 "
            "AND e.WT_DAY IS NOT NULL "
        )
        ep_params: list = list(allowed_adult_flags)
        if today_only:
            ep_query += " AND e.WT_DAY = ?"
            ep_params.append(today_wt_day)
        if title_filter:
            ep_query += " AND e.TITLE LIKE ?"
            ep_params.append(f"%{title_filter}%")
        if sub_filter:
            ep_query += " AND e.SUBTITLE LIKE ?"
            ep_params.append(f"%{sub_filter}%")
        ep_query += " ORDER BY CHG_CNT DESC, e.TITLE ASC, e.SUBTITLE ASC"

        ep_rows = con_l.execute(ep_query, ep_params).fetchall()

        for r in ep_rows:
            s_key = r["SERIES_KEY"]
            raw_title = r["TITLE"]
            raw_sub = r["SUBTITLE"]
            chg_cnt = int(r["CHG_CNT"] or 0)
            wt_day_val = _parse_wt_day(r["WT_DAY"])
            if wt_day_val is None:
                continue
            adult_val = _parse_is_adult(r["EFF_IS_ADULT"], r["EP_TYPE"])
            if adult_val not in allowed_adult_flags:
                continue

            try:
                parsed_imgs = json.loads(r["IMAGES_JSON"]) if r["IMAGES_JSON"] else []
            except Exception:
                parsed_imgs = []

            img_list = []
            for idx, item in enumerate(parsed_imgs, start=1):
                if isinstance(item, dict):
                    src = str(item.get("src") or "").strip()
                    raw_num = str(item.get("num") if item.get("num") is not None else idx).strip()
                else:
                    src = str(item or "").strip()
                    raw_num = str(idx)
                if not src:
                    continue
                m_num = re.search(r"(\d+)", raw_num)
                num_int = int(m_num.group(1)) if m_num else idx
                img_list.append((src, num_int))

            if img_list:
                tasks.append((s_key, raw_title, raw_sub, img_list, chg_cnt, wt_day_val, adult_val))

        tasks.sort(key=lambda x: (-x[4], x[1], x[2]))
        return tasks
    finally:
        try:
            con_l.execute("DETACH DATABASE s_db")
        except Exception:
            pass


def _fetch_next_download_task(
    con_l,
    gbun: str,
    title_filter: str | None,
    sub_filter: str | None,
    attempted_failed: set[tuple[int, str, str]],
    today_only: bool = True,
):
    """현재 우선순위 기준으로 아직 실패 제외되지 않은 최상위 미완료 1건을 반환합니다."""
    tasks = _load_download_tasks(
        con_l=con_l,
        gbun=gbun,
        title_filter=title_filter,
        sub_filter=sub_filter,
        today_only=today_only,
    )
    for task in tasks:
        if (task[6], task[1], task[2]) not in attempted_failed:
            return task
    return None


# --- [4. 강화된 다운로드 엔진] ---
def down(compress, cbz, alldown, title_filter, sub_filter, gbun="all"):
    norm_gbun, allowed_adult_flags, lock_tag = _resolve_gbun_filter(gbun)
    lock_name = f"copytoon_{lock_tag}.lock"
    DB_DIR = os.path.dirname(STATUS_DB)
    LOCK_FILE = os.path.join(DB_DIR, lock_name)

    if _is_any_down_lock_active(norm_gbun):
        log_and_print("⚠️ [중복 실행 방지] 이미 다운로드 엔진이 배경에서 가동 중입니다. 새로운 요청을 차단합니다.", "error")
        return

    try:
        with open(LOCK_FILE, "w", encoding="utf-8") as f:
            f.write(f"{os.getpid()}:{int(time.time())}")
    except Exception as e:
        log_and_print(f"❌ Lock 파일 생성 실패: {e}", "error")
        return

    host_backoff = {}
    proxies = get_proxy_dict()
    http_client = (
        cffi_requests.Session(proxies=proxies)
        if (HAS_CURL_CFFI and proxies)
        else (cffi_requests.Session() if HAS_CURL_CFFI else None)
    )
    fallback_session = _build_fallback_requests_session(proxies)

    saved_cookies = load_cookies_from_file()
    if saved_cookies:
        apply_cookies_to_sessions(http_client, fallback_session, saved_cookies)
        log_and_print(f"🍪 [쿠키 로드] {len(saved_cookies)}개 적용 ({COOKIE_FILE})")

    warmed_referers: set[str] = set()
    cfg_max_attempts, cfg_max_retries = get_retry_configs()
    if proxies:
        log_and_print(f"🌐 [다운로드 프록시 적용] {proxies['http']}")
    log_and_print(f"⚙️ [재시도 설정] max_attempts={cfg_max_attempts}, max_retries={cfg_max_retries}")

    try:
        today_wt_day = get_today_wt_day(sunday_is_zero=True)
        today_only = not bool(title_filter or sub_filter)
        if today_only:
            logger.info(f"== [{norm_gbun}] 다운로드 엔진 가동 (오늘 요일 wt_day={today_wt_day}, IS_ADULT={allowed_adult_flags}) ==")
        else:
            logger.info(f"== [{norm_gbun}] 다운로드 엔진 가동 (개별 필터: title={title_filter}, sub={sub_filter}, IS_ADULT={allowed_adult_flags}) ==")

        total, used, free = shutil.disk_usage(WEBTOON_PATH)
        free_gb = free // (2**30)

        if free_gb < 2:
            log_and_print(f"!!! [중단] 디스크 공간 부족: {free_gb}GB 남음", "error")
            return

        active_base_url = get_active_base_url()

        for flag in allowed_adult_flags:
            os.makedirs(os.path.join(WEBTOON_PATH, "adult" if flag == 1 else "normal"), exist_ok=True)

        attempted_failed: set[tuple[int, str, str]] = set()

        while True:
            with get_list_db() as con_l:
                next_task = _fetch_next_download_task(
                    con_l=con_l,
                    gbun=norm_gbun,
                    title_filter=title_filter,
                    sub_filter=sub_filter,
                    attempted_failed=attempted_failed,
                    today_only=today_only,
                )

            if not next_task:
                break

            series_key, raw_title, raw_sub, img_list, chg_cnt, task_wt_day, task_is_adult = next_task
            item_gbun = "adult" if int(task_is_adult) == 1 else "normal"
            target_gbun_path = os.path.join(WEBTOON_PATH, item_gbun)
            os.makedirs(target_gbun_path, exist_ok=True)

            t_title = raw_title
            t_title_clean = sanitize_filename(raw_title.replace(" ", "").strip())
            t_sub_clean = sanitize_filename(raw_sub.replace(" ", "").strip())
            formatted_sub = format_subtitle(t_sub_clean)

            try:
                if _is_episode_already_done(task_is_adult, raw_title, raw_sub):
                    log_and_print(f"   ⏭️ [{item_gbun}] {t_title} - {formatted_sub} 이미 완료되어 스킵")
                    attempted_failed.add((task_is_adult, raw_title, raw_sub))
                    continue

                log_and_print(f"작업 시작 : {t_title_clean} - {formatted_sub} (IS_ADULT={task_is_adult}/{item_gbun}, wt_day={task_wt_day}, chg={chg_cnt})")

                cur_c = len(img_list)
                tar_c = cur_c

                log_and_print(f" -> [{item_gbun.upper()}|IS_ADULT={task_is_adult}] {t_title} {formatted_sub} ({cur_c}/{tar_c}, wt_day={task_wt_day}, chg={chg_cnt})")

                if cur_c <= 0:
                    attempted_failed.add((task_is_adult, raw_title, raw_sub))
                    continue

                f_path = os.path.join(target_gbun_path, t_title_clean, formatted_sub)
                os.makedirs(f_path, exist_ok=True)

                # 회차별 세션/쿠키 워밍업 및 Referer 기준 URL 준비
                ep_referer = resolve_image_url(series_key, active_base_url) if series_key else (active_base_url.rstrip("/") + "/")
                if ep_referer and ep_referer not in warmed_referers:
                    warmed_referers.add(ep_referer)
                    try:
                        warm_headers = dict(DEFAULT_HEADERS)
                        warm_headers["Referer"] = _sanitize_header_referer(ep_referer, active_base_url)
                        if http_client is not None:
                            http_client.get(ep_referer, headers=warm_headers, impersonate="chrome", timeout=20)
                        else:
                            fallback_session.get(ep_referer, headers=warm_headers, timeout=20)
                        save_cookies_to_file(http_client, fallback_session)
                    except Exception:
                        pass

                episode_complete_ready = True
                trap_count = 0
                failed_count = 0
                hit_404 = False
                hit_ssl_abort = False

                for raw_img_url, img_num in img_list:
                    img_url = resolve_image_url(raw_img_url, active_base_url)
                    img_file = os.path.join(f_path, f"{int(img_num):03d}.jpg")
                    host = urlparse(img_url).netloc
                    success = False
                    trap_detected = False
                    abort_episode_404 = False
                    saw_ssl_abort = False
                    saw_404 = False

                    if os.path.exists(img_file) and os.path.getsize(img_file) > 0:
                        is_trap, dhash_hex, min_dist = is_trap_image(img_file)
                        if is_trap:
                            trap_detected = True
                            trap_count += 1
                            episode_complete_ready = False
                            log_and_print(
                                f"  🚫 [{item_gbun}] {t_title} - {formatted_sub} 트랩 감지 ({int(img_num):03d}.jpg, "
                                f"dHash={dhash_hex}, dist={min_dist}) -> 회차 즉시 건너뜀",
                                "warning",
                            )
                            try:
                                os.remove(img_file)
                            except Exception:
                                pass
                        else:
                            success = True
                    else:
                        max_attempts = cfg_max_attempts
                        for attempt in range(max_attempts):
                            if host in host_backoff and host_backoff[host] > 0:
                                time.sleep(min(host_backoff[host], 5.0))
                            try:
                                r = _fetch_image_with_fallback(
                                    http_client=http_client,
                                    fallback_session=fallback_session,
                                    img_url=img_url,
                                    base_url=active_base_url,
                                    attempt=attempt,
                                    referer_url=ep_referer,
                                )

                                content_type = (r.headers.get("Content-Type") or "").lower() if getattr(r, "headers", None) else ""
                                if r.status_code == 200 and "text/html" in content_type:
                                    trap_detected = True
                                    trap_count += 1
                                    episode_complete_ready = False
                                    log_and_print(
                                        f"  🚫 [{item_gbun}] {t_title} - {formatted_sub} HTML 응답 차단 감지 "
                                        f"({int(img_num):03d}.jpg, profile={IMPERSONATE_PROFILES[attempt % len(IMPERSONATE_PROFILES)]}) -> 회차 즉시 건너뜀",
                                        "warning",
                                    )
                                    break

                                if r.status_code == 200 and len(r.content) > 0:
                                    with open(img_file, 'wb') as f:
                                        f.write(r.content)

                                    is_trap, dhash_hex, min_dist = is_trap_image(img_file)
                                    if is_trap:
                                        trap_detected = True
                                        trap_count += 1
                                        episode_complete_ready = False
                                        log_and_print(
                                            f"  🚫 [{item_gbun}] {t_title} - {formatted_sub} 트랩 감지 ({int(img_num):03d}.jpg, "
                                            f"dHash={dhash_hex}, dist={min_dist}) -> 회차 즉시 건너뜀",
                                            "warning",
                                        )
                                        try:
                                            os.remove(img_file)
                                        except Exception:
                                            pass
                                        break

                                    success = True
                                    host_backoff[host] = max(0.0, host_backoff.get(host, 0.0) - 0.25)
                                    time.sleep(0.25)
                                    break
                                elif r.status_code == 404:
                                    saw_404 = True
                                    wait_sec = min(1.5 * (2 ** attempt), 10.0)
                                    log_and_print(
                                        f"  - [{item_gbun}] {t_title} - {formatted_sub} "
                                        f"[시도 {attempt + 1}/{max_attempts}] HTTP 404 ({int(img_num):03d}.jpg, ct={content_type or 'unknown'})",
                                        "warning",
                                    )
                                    if attempt < max_attempts - 1:
                                        time.sleep(wait_sec)
                                else:
                                    wait_sec = min(1.5 * (2 ** attempt), 10.0)
                                    log_and_print(
                                        f"  - [{item_gbun}] {t_title} - {formatted_sub} "
                                        f"[시도 {attempt + 1}/{max_attempts}] 다운로드 실패 ({int(img_num):03d}.jpg): HTTP {r.status_code}"
                                    )
                                    if attempt < max_attempts - 1:
                                        time.sleep(wait_sec)
                            except Exception as e:
                                err_msg = str(e)
                                err_lower = err_msg.lower()
                                is_ssl_abort = _is_ssl_abort_error(err_msg)
                                is_reset = "reset" in err_lower or "104" in err_lower
                                if is_ssl_abort:
                                    saw_ssl_abort = True
                                    host_backoff[host] = min(host_backoff.get(host, 0.5) + 0.5, 3.0)
                                elif is_reset:
                                    host_backoff[host] = min(host_backoff.get(host, 0.5) + 0.5, 3.0)
                                wait_sec = min(1.5 * (2 ** attempt), 10.0)
                                log_and_print(
                                    f"  - [{item_gbun}] {t_title} - {formatted_sub} "
                                    f"[시도 {attempt + 1}/{max_attempts}] 에러 발생 ({int(img_num):03d}.jpg): {e}"
                                )
                                if attempt < max_attempts - 1:
                                    time.sleep(wait_sec)

                    if trap_detected:
                        episode_complete_ready = False
                        break

                    if not success and saw_404:
                        hit_404 = True
                        abort_episode_404 = True
                        failed_count += 1
                        episode_complete_ready = False
                        log_and_print(
                            f"  🛑 [{item_gbun}] {t_title} - {formatted_sub} HTTP 404 {max_attempts}회 실패 ({int(img_num):03d}.jpg) "
                            f"-> 남은 이미지 중단 및 미완료 처리",
                            "warning",
                        )
                        break

                    if not success and saw_ssl_abort:
                        hit_ssl_abort = True
                        episode_complete_ready = False
                        log_and_print(
                            f"  🛑 [{item_gbun}] {t_title} - {formatted_sub} SSL/연결 끊김 {max_attempts}회 실패 ({int(img_num):03d}.jpg) "
                            f"-> 남은 이미지 중단 및 미완료 처리",
                            "warning",
                        )
                        break

                    if not success:
                        failed_count += 1
                        episode_complete_ready = False
                        log_and_print(f"!!! [최종 실패] 이미지 URL 확인 필요: {int(img_num):03d}.jpg")
                        log_and_print(f" [{item_gbun}] {t_title} - {formatted_sub} URL: {img_url}", "error")

                    if abort_episode_404:
                        break

                actual_files = [
                    f for f in os.listdir(f_path)
                    if os.path.isfile(os.path.join(f_path, f)) and os.path.getsize(os.path.join(f_path, f)) > 0
                ]

                if not episode_complete_ready or failed_count > 0 or trap_count > 0 or hit_404 or hit_ssl_abort or len(actual_files) < tar_c:
                    if trap_count > 0 or hit_404 or hit_ssl_abort:
                        with get_status_db() as con_t:
                            con_t.execute(
                                """
                                INSERT INTO TRAP_SKIP (GBUN, TITLE, SUBTITLE, BLOCKED_CHG_COUNT, IS_ADULT, UPDATED_AT)
                                VALUES (?, ?, ?, ?, ?, ?)
                                ON CONFLICT(GBUN, TITLE, SUBTITLE) DO UPDATE SET
                                    BLOCKED_CHG_COUNT = MAX(TRAP_SKIP.BLOCKED_CHG_COUNT, EXCLUDED.BLOCKED_CHG_COUNT),
                                    IS_ADULT = EXCLUDED.IS_ADULT,
                                    UPDATED_AT = EXCLUDED.UPDATED_AT
                                """,
                                (item_gbun, raw_title, raw_sub, int(chg_cnt or 0), task_is_adult, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                            )
                            con_t.commit()
                        export_trap_skip_to_json()
                    log_and_print(
                        f"-> [{item_gbun}] {t_title} - {formatted_sub} [미완료 보류] "
                        f"정상={len(actual_files)}/{tar_c}, 실패={failed_count}, 트랩={trap_count}, 404={int(hit_404)}, ssl={int(hit_ssl_abort)}"
                    )
                    attempted_failed.add((task_is_adult, raw_title, raw_sub))
                    continue

                for file in actual_files:
                    fp = os.path.join(f_path, file)
                    try:
                        with open(fp, 'ab') as f:
                            f.flush()
                            os.fsync(f.fileno())
                    except Exception as e:
                        log_and_print(f"파일 동기화 중 오류: {file} - {e}")
                time.sleep(2)

                with get_list_db() as con_meta:
                    comic_info_bytes = build_comic_info_xml(
                        con_l=con_meta,
                        gbun=item_gbun,
                        series_key=series_key,
                        raw_title=raw_title,
                        formatted_sub=formatted_sub,
                        page_count=len(actual_files),
                        is_adult=task_is_adult,
                    )

                is_compression_success = True

                if str(compress) == '1':
                    ext = ".cbz" if str(cbz) == '1' else ".zip"
                    parent_dir = os.path.dirname(f_path)
                    z_name = os.path.join(parent_dir, f"{formatted_sub}{ext}")
                    temp_z_name = z_name + ".tmp"

                    max_retries = cfg_max_retries
                    is_valid_zip = False

                    for retry_attempt in range(1, max_retries + 1):
                        if os.path.exists(temp_z_name):
                            try:
                                os.remove(temp_z_name)
                            except:
                                pass

                        try:
                            log_and_print(f"   📦 [{item_gbun}] 압축 진행 중... (시도 {retry_attempt}/{max_retries})")

                            valid_img_files = sorted([
                                f for f in actual_files
                                if os.path.getsize(os.path.join(f_path, f)) > 0
                            ])

                            with zipfile.ZipFile(temp_z_name, 'w', zipfile.ZIP_DEFLATED) as z:
                                for file in valid_img_files:
                                    fp = os.path.join(f_path, file)
                                    if os.path.exists(fp) and os.path.getsize(fp) > 0:
                                        z.write(fp, arcname=file)
                                    else:
                                        logger.error(f"⚠️ [{item_gbun}] {t_title} - {file} 파일이 0바이트라 압축에서 제외됨")
                                z.writestr("ComicInfo.xml", comic_info_bytes)

                            if os.path.exists(temp_z_name) and os.path.getsize(temp_z_name) > 22:
                                with zipfile.ZipFile(temp_z_name, 'r') as verify_z:
                                    bad_file = verify_z.testzip()
                                    zip_content_list = verify_z.namelist()
                                    expected_files = sorted(valid_img_files + ["ComicInfo.xml"])

                                    if bad_file is None and len(zip_content_list) == len(expected_files) and sorted(zip_content_list) == expected_files:
                                        is_valid_zip = True
                                        break
                                    else:
                                        log_and_print(f"❌ [검수 실패] {t_title} - {formatted_sub} 목록 대조 불일치 혹은 빈 압축 파일 감지 (재시도)", "error")

                        except Exception as e:
                            log_and_print(f"⚠️ [압축 에러] {t_title} - {formatted_sub} (시도 {retry_attempt} 실패): {e}", "error")

                        time.sleep(0.5)

                    if is_valid_zip:
                        if os.path.exists(z_name):
                            try:
                                os.remove(z_name)
                            except:
                                pass

                        shutil.move(temp_z_name, z_name)

                        if os.path.exists(z_name) and os.path.getsize(z_name) > 22:
                            shutil.rmtree(f_path, ignore_errors=True)
                            log_and_print(f"-> [{item_gbun}] {t_title} - {formatted_sub} ComicInfo.xml 포함 및 무결성 검수 통과 완료 (원본 정리)")
                        else:
                            log_and_print(f"⚠️ [경고] {t_title} - {formatted_sub} 최종 파일이 빈 껍데기(22바이트)로 확인됨! 원본 보존.", "error")
                            is_compression_success = False
                    else:
                        log_and_print(f"💥 [치명적 오류] {t_title} - {formatted_sub} 총 {max_retries}회 대조 검수 실패. 다음 주기에 재시도합니다.", "error")
                        if os.path.exists(temp_z_name):
                            try:
                                os.remove(temp_z_name)
                            except:
                                pass
                        is_compression_success = False
                else:
                    try:
                        with open(os.path.join(f_path, "ComicInfo.xml"), "wb") as xf:
                            xf.write(comic_info_bytes)
                    except Exception as xe:
                        log_and_print(f"⚠️ ComicInfo.xml 저장 실패 ({t_title} - {formatted_sub}): {xe}", "warning")
                        is_compression_success = False

                if is_compression_success:
                    with get_status_db() as con_s:
                        con_s.execute("INSERT OR REPLACE INTO STATUS (TITLE, SUBTITLE, COMPLETE) VALUES (?,?,?)", (raw_title, raw_sub, 'True'))
                        con_s.execute("DELETE FROM TRAP_SKIP WHERE GBUN = ? AND TITLE = ? AND SUBTITLE = ?", (item_gbun, raw_title, raw_sub))
                        con_s.commit()
                    export_trap_skip_to_json()
                    with get_list_db() as con_done:
                        con_done.execute(
                            "UPDATE EPISODES SET COMPLETE = 'True' "
                            "WHERE COALESCE(IS_ADULT, CASE WHEN LOWER(COALESCE(EP_TYPE, '')) = 'adult' THEN 1 ELSE 0 END) = ? "
                            "AND TITLE = ? AND SUBTITLE = ?",
                            (task_is_adult, raw_title, raw_sub),
                        )
                        con_done.commit()
                    log_and_print(f"-> [{item_gbun}|IS_ADULT={task_is_adult}] {t_title} - {formatted_sub} DB등록 완료")
                else:
                    log_and_print(f"-> [{item_gbun}] {t_title} - {formatted_sub} 검증 실패로 인해 이번 주기 DB 완료 등록 보류")
                    attempted_failed.add((task_is_adult, raw_title, raw_sub))

            except Exception as loop_e:
                logger.error(f"회차 처리 중 오류 [{item_gbun}] {t_title} - {raw_sub} : {loop_e}")
                attempted_failed.add((task_is_adult, raw_title, raw_sub))

        logger.info(f"== [{norm_gbun}] 다운로드 엔진 완료 ==")

    except Exception as e:
        logger.error(f"Down Error: {e}")

    finally:
        save_cookies_to_file(http_client, fallback_session)
        try:
            fallback_session.close()
        except Exception:
            pass
        try:
            if http_client is not None:
                http_client.close()
        except Exception:
            pass
        if os.path.exists(LOCK_FILE):
            try:
                os.remove(LOCK_FILE)
                log_and_print("🧹 엔진 가동 안정화 종료 및 Lock 파일 해제 완료.")
            except Exception as remove_e:
                logger.error(f"Lock 파일 제거 실패: {remove_e}")


def _build_page_numbers(current_page: int, total_pages: int, window: int = 2) -> list[int | None]:
    """전체 페이지가 많아도 현재 페이지 주변과 양 끝만 반환합니다. (중간 생략은 None)"""
    if total_pages <= 1:
        return [1]
    pages = {1, total_pages}
    for p in range(current_page - window, current_page + window + 1):
        if 1 <= p <= total_pages:
            pages.add(p)
    sorted_pages = sorted(pages)
    result: list[int | None] = []
    prev = None
    for p in sorted_pages:
        if prev is not None and p - prev > 1:
            result.append(None)
        result.append(p)
        prev = p
    return result


# --- [5. 웹 라우트] ---
@webtoon.route('/')
def index():
    if not session.get('logFlag'):
        return redirect(url_for('main.index'))
    bot_token = sync_bot_token_between_file_and_db()
    chat_id = get_config('chat_id')
    proxy_url = get_config('proxy_url') or ''
    max_attempts, max_retries = get_retry_configs()
    with _INSTANT_STATE_LOCK:
        cur_opts = dict(_INSTANT_OPTIONS)
    return render_template(
        'webtoon.html',
        gbun=cur_opts.get('gbun', 'all'),
        compress=cur_opts.get('compress', '1'),
        cbz=cur_opts.get('cbz', '1'),
        bot_token=bot_token,
        chat_id=chat_id,
        proxy_url=proxy_url,
        max_attempts=max_attempts,
        max_retries=max_retries,
    )


@webtoon.route('index_list')
def index_list():
    raw_gbun = request.args.get('gbun', 'all').strip().lower()
    gbun = raw_gbun if raw_gbun in ('all', 'normal', 'adult') else 'all'
    search = request.args.get('search', '').strip()
    page = request.args.get('page', type=int, default=1)

    with get_list_db() as con:
        cur = con.cursor()
        has_adult = bool(cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='TOON'").fetchone())
        has_normal = bool(cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='TOON_NORMAL'").fetchone())

        if not has_adult and not has_normal:
            return render_template('webtoon_list.html', wow=[], pagination=None, gbun=gbun, search=search)

        where = "WHERE TITLE LIKE ?" if search else ""
        param = [f"%{search}%"] if search else []

        if gbun == 'all' and has_adult and has_normal:
            source_sql = """
                SELECT 'adult' AS GBUN, TITLE, SUBTITLE, WEBTOON_IMAGE_NUMBER, TOTAL_COUNT FROM TOON
                UNION ALL
                SELECT 'normal' AS GBUN, TITLE, SUBTITLE, WEBTOON_IMAGE_NUMBER, TOTAL_COUNT FROM TOON_NORMAL
            """
            query = f"""
                SELECT
                    GBUN,
                    TITLE,
                    SUBTITLE,
                    MAX(TOTAL_COUNT) AS TOTAL_COUNT,
                    COUNT(DISTINCT WEBTOON_IMAGE_NUMBER) AS CURRENT_COUNT
                FROM ({source_sql})
                {where}
                GROUP BY GBUN, TITLE, SUBTITLE
                ORDER BY TITLE ASC, SUBTITLE ASC
                LIMIT 15 OFFSET {(page - 1) * 15}
            """
            count_query = f"SELECT COUNT(*) FROM (SELECT 1 FROM ({source_sql}) {where} GROUP BY GBUN, TITLE, SUBTITLE)"
            cur.execute(query, param)
            wow = cur.fetchall()
            cur.execute(count_query, param)
            total = cur.fetchone()[0]
        else:
            effective_gbun = 'adult' if (gbun == 'adult' or not has_normal) else 'normal'
            table = 'TOON' if effective_gbun == 'adult' else 'TOON_NORMAL'
            query = f"""
                SELECT
                    '{effective_gbun}' AS GBUN,
                    TITLE,
                    SUBTITLE,
                    MAX(TOTAL_COUNT) AS TOTAL_COUNT,
                    COUNT(DISTINCT WEBTOON_IMAGE_NUMBER) AS CURRENT_COUNT
                FROM {table}
                {where}
                GROUP BY TITLE, SUBTITLE
                ORDER BY TITLE ASC, SUBTITLE ASC
                LIMIT 15 OFFSET {(page - 1) * 15}
            """
            count_query = f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} {where} GROUP BY TITLE, SUBTITLE)"
            cur.execute(query, param)
            wow = cur.fetchall()
            cur.execute(count_query, param)
            total = cur.fetchone()[0]

    pagination = Pagination(page=page, total=total, per_page=15, bs_version=4, add_args={'gbun': gbun, 'search': search})
    return render_template('webtoon_list.html', wow=wow, pagination=pagination, gbun=gbun, search=search)


@webtoon.route('/alim_list')
def alim_list():
    per_page = 15
    adult_page = request.args.get('adult_page', type=int, default=1)
    normal_page = request.args.get('normal_page', type=int, default=1)
    active_tab = request.args.get('tab', 'adult').strip().lower()
    if active_tab not in ('adult', 'normal'):
        active_tab = 'adult'

    wt_day_key, target_wt_day, wt_day_label = _resolve_alim_wt_day_filter(request.args.get('wt_day'))

    try:
        def get_db_data(table_name, gbun, page):
            is_adult_num = 1 if gbun == 'adult' else 0
            with get_list_db() as con:
                ep_day_map: dict[tuple[str, str], int | None] = {}
                try:
                    ep_rows = con.execute(
                        """
                        SELECT TITLE, SUBTITLE, WT_DAY
                        FROM EPISODES
                        WHERE COALESCE(IS_ADULT, CASE WHEN LOWER(COALESCE(EP_TYPE, '')) = 'adult' THEN 1 ELSE 0 END) = ?
                        """,
                        (is_adult_num,),
                    ).fetchall()
                    for er in ep_rows:
                        ep_day_map[(er["TITLE"], er["SUBTITLE"])] = _parse_wt_day(er["WT_DAY"])
                except Exception as ep_err:
                    logger.warning(f"EPISODES 요일 정보 조회 경고 ({gbun}): {ep_err}")

                con.execute(f"ATTACH DATABASE '{STATUS_DB}' AS s_db")
                try:
                    rows = con.execute(
                        f"""
                        SELECT
                            a.TITLE AS TITLE,
                            a.SUBTITLE AS SUBTITLE,
                            CASE WHEN s.COMPLETE = 'True' THEN 1 ELSE 0 END AS IS_DONE,
                            CASE WHEN t.SUBTITLE IS NOT NULL THEN 1 ELSE 0 END AS IS_TRAP
                        FROM {table_name} a
                        LEFT JOIN s_db.STATUS s
                            ON a.TITLE = s.TITLE AND a.SUBTITLE = s.SUBTITLE
                        LEFT JOIN s_db.TRAP_SKIP t
                            ON t.GBUN = ? AND t.TITLE = a.TITLE AND t.SUBTITLE = a.SUBTITLE
                        GROUP BY a.TITLE, a.SUBTITLE
                        ORDER BY a.TITLE ASC, a.SUBTITLE DESC
                        """,
                        (gbun,),
                    ).fetchall()
                finally:
                    try:
                        con.execute("DETACH DATABASE s_db")
                    except Exception:
                        pass

            completed_cnt = 0
            failed_cnt = 0
            total_cnt = 0
            grouped_map = {}

            for r in rows:
                row_day = ep_day_map.get((r["TITLE"], r["SUBTITLE"]))
                if target_wt_day is not None and row_day != target_wt_day:
                    continue

                total_cnt += 1
                is_done = int(r["IS_DONE"] or 0) == 1
                if is_done:
                    completed_cnt += 1
                    continue

                failed_cnt += 1
                is_trap = int(r["IS_TRAP"] or 0) == 1
                title = r["TITLE"]
                if title not in grouped_map:
                    grouped_map[title] = {
                        "TITLE": title,
                        "FAIL_CNT": 0,
                        "TRAP_CNT": 0,
                        "SUBTITLES": [],
                    }
                grouped_map[title]["FAIL_CNT"] += 1
                grouped_map[title]["SUBTITLES"].append(r["SUBTITLE"])
                if is_trap:
                    grouped_map[title]["TRAP_CNT"] += 1

            all_details = []
            for g in grouped_map.values():
                has_trap = g["TRAP_CNT"] > 0
                label = f"트랩 보류 ({g['FAIL_CNT']}건)" if has_trap else f"미완료/실패 ({g['FAIL_CNT']}건)"
                all_details.append({
                    "TITLE": g["TITLE"],
                    "SUBTITLES_TEXT": ", ".join(g["SUBTITLES"]),
                    "STATUS_LABEL": label,
                    "HAS_TRAP": has_trap,
                })

            total_items = len(all_details)
            total_pages = max(1, (total_items + per_page - 1) // per_page)
            current_page = max(1, min(page, total_pages))
            start_idx = (current_page - 1) * per_page
            paged_details = all_details[start_idx:start_idx + per_page]

            summary = {
                "FAILED": failed_cnt,
                "COMPLETED": completed_cnt,
                "TOTAL": total_cnt,
            }
            page_info = {
                "page": current_page,
                "per_page": per_page,
                "total": total_items,
                "total_pages": total_pages,
                "page_numbers": _build_page_numbers(current_page, total_pages, window=2),
            }
            return summary, paged_details, page_info

        adult_sum, adult_list, adult_page_info = get_db_data('TOON', 'adult', adult_page)
        normal_sum, normal_list, normal_page_info = get_db_data('TOON_NORMAL', 'normal', normal_page)

        return render_template(
            'webtoon_alim_list.html',
            adult=adult_sum,
            adult_list=adult_list,
            adult_page_info=adult_page_info,
            normal=normal_sum,
            normal_list=normal_list,
            normal_page_info=normal_page_info,
            active_tab=active_tab,
            wt_day=wt_day_key,
            wt_day_label=wt_day_label,
        )
    except Exception as e:
        logger.error(f"다운로드 현황판 로드 에러: {e}")
        empty_page = {"page": 1, "per_page": per_page, "total": 0, "total_pages": 1, "page_numbers": [1]}
        return render_template(
            'webtoon_alim_list.html',
            adult=None,
            adult_list=[],
            adult_page_info=empty_page,
            normal=None,
            normal_list=[],
            normal_page_info=empty_page,
            active_tab=active_tab,
            wt_day=wt_day_key,
            wt_day_label=wt_day_label,
        )


@webtoon.route('/alim_untrap_retry', methods=['POST'])
def alim_untrap_retry():
    """선택한 제목의 트랩 보류를 해제하고 백그라운드에서 재다운로드를 시작합니다."""
    gbun = (request.form.get('gbun') or 'adult').strip().lower()
    if gbun not in ('adult', 'normal'):
        gbun = 'adult'
    title = (request.form.get('title') or '').strip()
    wt_day = (request.form.get('wt_day') or 'all').strip()
    if title:
        with get_status_db() as con_s:
            con_s.execute("DELETE FROM TRAP_SKIP WHERE GBUN = ? AND TITLE = ?", (gbun, title))
            con_s.commit()
        export_trap_skip_to_json()
        threading.Thread(target=down, args=('1', '1', 'True', title, None, gbun)).start()
    return redirect(url_for(
        'webtoon.alim_list',
        tab=gbun,
        wt_day=wt_day,
        adult_page=request.form.get('adult_page', 1),
        normal_page=request.form.get('normal_page', 1),
    ))


@webtoon.route('/alim_ignore_title', methods=['POST'])
def alim_ignore_title():
    """선택한 제목의 회차들을 완료(무시) 처리해 미완료 목록에서 제외합니다."""
    gbun = (request.form.get('gbun') or 'adult').strip().lower()
    if gbun not in ('adult', 'normal'):
        gbun = 'adult'
    title = (request.form.get('title') or '').strip()
    wt_day = (request.form.get('wt_day') or 'all').strip()
    table_name = 'TOON' if gbun == 'adult' else 'TOON_NORMAL'
    is_adult_val = 1 if gbun == 'adult' else 0

    if title:
        with get_list_db() as con_l:
            subs = [
                r["SUBTITLE"]
                for r in con_l.execute(f"SELECT DISTINCT SUBTITLE FROM {table_name} WHERE TITLE = ?", (title,)).fetchall()
            ]
            con_l.execute(
                "UPDATE EPISODES SET COMPLETE = 'True' WHERE TITLE = ? AND COALESCE(IS_ADULT, 0) = ?",
                (title, is_adult_val),
            )
            con_l.commit()

        with get_status_db() as con_s:
            con_s.execute("DELETE FROM TRAP_SKIP WHERE GBUN = ? AND TITLE = ?", (gbun, title))
            for sub in subs:
                con_s.execute(
                    "INSERT OR REPLACE INTO STATUS (TITLE, SUBTITLE, COMPLETE) VALUES (?, ?, 'True')",
                    (title, sub),
                )
            con_s.commit()
        export_trap_skip_to_json()

    return redirect(url_for(
        'webtoon.alim_list',
        tab=gbun,
        wt_day=wt_day,
        adult_page=request.form.get('adult_page', 1),
        normal_page=request.form.get('normal_page', 1),
    ))


@webtoon.route('/db_redownload_reset')
def db_redownload_reset():
    with get_status_db() as con:
        con.execute("DELETE FROM STATUS")
        con.commit()
    try:
        with get_list_db() as con_l:
            con_l.execute("UPDATE EPISODES SET COMPLETE = 'False'")
            con_l.commit()
    except Exception as e:
        logger.warning(f"EPISODES COMPLETE 초기화 중 경고: {e}")
    return "<script>alert('재다운로드 상태 리셋 완료'); history.back();</script>"


@webtoon.route('/db_list_reset')
def db_list_reset():
    with get_status_db() as con:
        con.execute(
            "INSERT INTO CONFIG (KEY, VALUE) VALUES ('last_telegram_update_id', '0') "
            "ON CONFLICT(KEY) DO UPDATE SET VALUE = '0'"
        )
        con.commit()
    return "<script>alert('수집 ID 리셋 완료'); history.back();</script>"


@webtoon.route('db_vacuum')
def run_vacuum():
    threading.Thread(target=db_optimize).start()
    return "<script>alert('최적화 시작'); history.back();</script>"


@webtoon.route("now")
def now_down():
    gbun = request.args.get('gbun', 'all')
    if 'proxy_url' in request.args:
        set_config('proxy_url', normalize_proxy_url(request.args.get('proxy_url')))
    if 'max_attempts' in request.args:
        set_config('max_attempts', _parse_positive_int(request.args.get('max_attempts'), 3, 1, 20))
    if 'max_retries' in request.args:
        set_config('max_retries', _parse_positive_int(request.args.get('max_retries'), 3, 1, 10))
    threading.Thread(
        target=down,
        args=(
            request.args.get('compress', '1'),
            request.args.get('cbz', '1'),
            'True',
            request.args.get('title'),
            request.args.get('subtitle'),
            gbun,
        ),
    ).start()
    return "<script>alert('다운로드 시작'); history.back();</script>"


@webtoon.route('webtoon_list_sync')
def start_sync_route():
    bot_token = request.args.get('bot_token')
    chat_id = request.args.get('chat_id')
    compress = request.args.get('compress', '1')
    cbz = request.args.get('cbz', '1')
    gbun = request.args.get('gbun', 'all')

    if 'proxy_url' in request.args:
        set_config('proxy_url', normalize_proxy_url(request.args.get('proxy_url')))
    if 'max_attempts' in request.args:
        set_config('max_attempts', _parse_positive_int(request.args.get('max_attempts'), 3, 1, 20))
    if 'max_retries' in request.args:
        set_config('max_retries', _parse_positive_int(request.args.get('max_retries'), 3, 1, 10))
    if bot_token and bot_token.strip():
        clean_token = bot_token.strip()
        set_config('bot_token', clean_token)
        save_bot_token_to_file(clean_token)
    if chat_id:
        set_config('chat_id', chat_id)

    update_instant_download_options(compress=compress, cbz=cbz, gbun=gbun)
    _ensure_instant_worker_started()

    # 기존 별도 다운 스케줄 잡이 남아 있다면 정리
    for stale_id in ("auto_down_all", "auto_down_normal", "auto_down_adult"):
        try:
            if scheduler.get_job(stale_id):
                scheduler.remove_job(stale_id)
        except Exception:
            pass

    t_str = request.args.get('start_time', '*/5 * * * *')
    scheduler.add_job(
        tel_send_message,
        trigger=CronTrigger.from_crontab(t_str),
        id='webtoon_list_sync',
        args=[None],
        replace_existing=True,
        max_instances=1,
    )
    return redirect(url_for('webtoon.index'))
