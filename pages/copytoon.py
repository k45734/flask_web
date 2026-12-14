#-*- coding: utf-8 -*-
import os, sys, sqlite3, logging, asyncio, base64, requests, json, time, re, zipfile, shutil, platform, threading, io, subprocess
from xml.etree.ElementTree import Element, SubElement, tostring
from flask import Blueprint, render_template, request, session, redirect, url_for
from bs4 import BeautifulSoup as bs
from datetime import datetime
from urllib.parse import urljoin, urlparse
from apscheduler.triggers.cron import CronTrigger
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
WEBTOON_PATH = at[0] + '/data/webtoon'
SITE_CONFIG_FILE = at[0] + '/data/site_config.json'
BOT_TOKEN_FILE = at[0] + '/data/bot_token.json'
DEFAULT_WEBTOON_BASE_URL = "https://016.toonkor.net"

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


def log_and_print(msg, level="info"):
    """출력과 로그 기록을 동시에 처리하는 통합 함수"""
    if level == "info":
        logger.info(msg)
    elif level == "error":
        logger.error(msg)
    elif level == "warning":
        logger.warning(msg)
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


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
    """기존 EPISODES 테이블에 누락된 컬럼이 있으면 추가합니다."""
    cols = {
        row["name"].upper()
        for row in con.execute("PRAGMA table_info(EPISODES)").fetchall()
    }
    if "TOON_IMG_CHANGE_COUNT" not in cols:
        con.execute("ALTER TABLE EPISODES ADD COLUMN TOON_IMG_CHANGE_COUNT INTEGER DEFAULT 0")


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
        "TOON_IMG_CHANGE_COUNT INTEGER DEFAULT 0, COMPLETE TEXT DEFAULT 'False', UPDATED_AT TEXT, "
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
        "BLOCKED_CHG_COUNT INTEGER NOT NULL DEFAULT 0, UPDATED_AT TEXT, "
        "PRIMARY KEY(GBUN, TITLE, SUBTITLE))"
    )
    return con


def _clear_trap_skip(ep_type: str, title: str, subtitle: str):
    """회차가 갱신/수정될 때 TRAP_SKIP에서 해당 (GBUN, TITLE, SUBTITLE) 항목을 제거합니다."""
    try:
        with get_status_db() as con_t:
            con_t.execute(
                "DELETE FROM TRAP_SKIP WHERE GBUN = ? AND TITLE = ? AND SUBTITLE = ?",
                (ep_type, title, subtitle),
            )
            con_t.commit()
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


def _parse_change_count(raw_val) -> int | None:
    """TOON_IMG_CHANGE_COUNT 값을 정수로 파싱합니다. 없으면 None을 반환합니다."""
    if raw_val is None or raw_val == "":
        return None
    try:
        return int(raw_val)
    except (ValueError, TypeError):
        return None


def _should_update_episode(
    con,
    ep_type: str,
    series_key: str,
    subtitle: str,
    incoming_change_count: int | None,
) -> tuple[bool, int | None, str]:
    """
    기존 EPISODES 행의 TOON_IMG_CHANGE_COUNT와 비교해 갱신 여부를 판단합니다.
    - 기존 행이 없으면 갱신 (True)
    - 수신 값에 toon_img_change_count가 없으면(None) 갱신 (True)
    - 수신 값이 기존 값보다 높으면 갱신 (True)
    - 수신 값이 기존 값보다 낮거나 같으면 스킵 (False)
    반환: (should_update, existing_change_count, reason)
    """
    row = con.execute(
        "SELECT TOON_IMG_CHANGE_COUNT FROM EPISODES WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?",
        (ep_type, series_key, subtitle),
    ).fetchone()

    if row is None:
        return True, None, "신규 회차"

    existing_count = _parse_change_count(row["TOON_IMG_CHANGE_COUNT"])
    if existing_count is None:
        existing_count = 0

    if incoming_change_count is None:
        return True, existing_count, "변경 카운트 필드 없음(기존 호환 갱신)"

    if incoming_change_count > existing_count:
        return True, existing_count, f"변경 카운트 증가 ({existing_count} -> {incoming_change_count})"

    return False, existing_count, f"변경 카운트 미증가 ({existing_count} >= {incoming_change_count})"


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
) -> tuple[bool, int]:
    """
    DATA_Z 기준 회차(EPISODES)를 조건부 갱신하고 평탄화 테이블도 동기화합니다.
    갱신된 회차는 TRAP_SKIP에서도 제거해 재다운로드 대상이 되게 합니다.
    반환: (updated, img_count)
    """
    should_update, existing_count, reason = _should_update_episode(
        con=con,
        ep_type=ep_type,
        series_key=series_key,
        subtitle=subtitle,
        incoming_change_count=toon_img_change_count,
    )
    if not should_update:
        log_and_print(f"      ⏭️ [{ep_type}] {title} > {subtitle} 업데이트 스킵 ({reason})")
        return False, 0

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
    effective_change_count = (
        toon_img_change_count
        if toon_img_change_count is not None
        else (existing_count if existing_count is not None else 0)
    )

    con.execute(
        """
        INSERT INTO EPISODES (
            EP_TYPE, SERIES_KEY, TITLE, SUBTITLE, SITE, EP_URL,
            IMAGES_JSON, IMG_COUNT, TOON_IMG_CHANGE_COUNT, COMPLETE, UPDATED_AT
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'False', ?)
        ON CONFLICT(EP_TYPE, SERIES_KEY, SUBTITLE) DO UPDATE SET
            TITLE = EXCLUDED.TITLE,
            SITE = COALESCE(EXCLUDED.SITE, EPISODES.SITE),
            EP_URL = COALESCE(EXCLUDED.EP_URL, EPISODES.EP_URL),
            IMAGES_JSON = EXCLUDED.IMAGES_JSON,
            IMG_COUNT = EXCLUDED.IMG_COUNT,
            TOON_IMG_CHANGE_COUNT = EXCLUDED.TOON_IMG_CHANGE_COUNT,
            COMPLETE = 'False',
            UPDATED_AT = EXCLUDED.UPDATED_AT
        """,
        (
            ep_type,
            series_key,
            title,
            subtitle,
            site,
            ep_url,
            images_json,
            img_count,
            effective_change_count,
            ts,
        ),
    )
    _sync_flat_rows(con, ep_type, title, subtitle, normalized_imgs)
    _clear_trap_skip(ep_type, title, subtitle)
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
    """봇 API를 사용하여 텔레그램 채널의 압축 데이터를 수신"""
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
    - 신형 dict 포맷: {"type": ..., "series": {...}, "episode": {...}}
    - 구형 list 포맷도 호환 처리합니다.
    """
    try:
        payload = decode_data_z_message(msg_text)
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        if isinstance(payload, list):
            if not payload:
                log_and_print("   ⚠️ 빈 리스트 DATA_Z 패키지 스킵", "warning")
                return False

            rows_data = [payload] if not isinstance(payload[0], (list, dict)) else payload
            grouped_rows = {}
            grouped_change_counts = {}

            for item in rows_data:
                if isinstance(item, dict):
                    ep_type = str(item.get("type") or item.get("gbun") or "normal").strip().lower()
                    title = str(item.get("title") or item.get("TITLE") or "").strip()
                    subtitle = format_subtitle(str(item.get("subtitle") or item.get("SUBTITLE") or "").strip())
                    raw_src = str(item.get("src") or item.get("url") or item.get("WEBTOON_IMAGE") or "").strip()
                    raw_num = item.get("num") or item.get("WEBTOON_IMAGE_NUMBER") or 0
                    raw_chg = _parse_change_count(
                        item.get("toon_img_change_count")
                        if "toon_img_change_count" in item
                        else item.get("TOON_IMG_CHANGE_COUNT")
                    )
                elif isinstance(item, (list, tuple)) and len(item) >= 4:
                    ep_type = str(item[0] or "normal").strip().lower()
                    title = str(item[1] or "").strip()
                    subtitle = format_subtitle(str(item[2] or "").strip())
                    raw_src = str(item[3] or "").strip()
                    raw_num = item[4] if len(item) >= 5 else 0
                    raw_chg = _parse_change_count(item[5]) if len(item) >= 6 else None
                else:
                    continue

                if not title or not subtitle or not raw_src:
                    continue

                m_num = re.search(r"(\d+)", str(raw_num or ""))
                img_num = int(m_num.group(1)) if m_num else 0
                key = (ep_type, title, subtitle)
                grouped_rows.setdefault(key, []).append((img_num, raw_src))
                if raw_chg is not None:
                    prev_g = grouped_change_counts.get(key)
                    grouped_change_counts[key] = raw_chg if prev_g is None else max(prev_g, raw_chg)

            if not grouped_rows:
                log_and_print("   ⚠️ 구형 리스트 패키지에서 유효한 이미지 행을 찾지 못함", "warning")
                return False

            with get_list_db() as con:
                for (ep_type, title, subtitle), img_pairs in grouped_rows.items():
                    normalized_pairs = []
                    seen_nums = set()
                    for idx_p, (inum, src) in enumerate(img_pairs, start=1):
                        final_num = inum if inum > 0 else idx_p
                        if final_num in seen_nums:
                            continue
                        seen_nums.add(final_num)
                        normalized_pairs.append({"num": f"{final_num:03d}", "src": src})

                    normalized_pairs.sort(key=lambda x: int(x["num"]))
                    series_key = f"/{title}"
                    chg_cnt = grouped_change_counts.get((ep_type, title, subtitle))
                    updated, img_count = _upsert_episode_record(
                        con=con,
                        ep_type=ep_type,
                        series_key=series_key,
                        title=title,
                        subtitle=subtitle,
                        images=normalized_pairs,
                        now_str=now_str,
                        toon_img_change_count=chg_cnt,
                    )
                    if updated:
                        log_and_print(
                            f"      ✨ [구형호환/{ep_type}] {title} > {subtitle} 저장 완료 "
                            f"({img_count}장, chg={chg_cnt})"
                        )
                con.commit()
            return True

        if not isinstance(payload, dict):
            log_and_print(f"   ❌ 지원하지 않는 DATA_Z 타입: {type(payload).__name__}", "warning")
            return False

        ep_type = str(payload.get("type") or "normal").strip().lower()
        is_adult = 1 if ep_type == "adult" else 0

        series_info = payload.get("series") or {}
        episode_info = payload.get("episode") or {}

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

            should_update, _, skip_reason = _should_update_episode(
                con=con,
                ep_type=ep_type,
                series_key=series_key,
                subtitle=subtitle,
                incoming_change_count=incoming_change_count,
            )
            if not should_update:
                con.execute(
                    "DELETE FROM EPISODE_PARTS WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?",
                    (ep_type, series_key, subtitle),
                )
                con.commit()
                log_and_print(f"      ⏭️ [{ep_type}] {title} > {subtitle} 수신 스킵 ({skip_reason})")
                return True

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
                    f"({len(received_part_nums)}/{expected_total})"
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
            )

            con.execute(
                "DELETE FROM EPISODE_PARTS WHERE EP_TYPE = ? AND SERIES_KEY = ? AND SUBTITLE = ?",
                (ep_type, series_key, subtitle),
            )
            con.commit()

        if updated:
            log_and_print(
                f"      ✨ [{ep_type}] {title} > {subtitle} 병합 저장 완료 "
                f"({saved_count}/{total_img_count}장, {expected_total}파트, chg={incoming_change_count})"
            )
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
    is_adult = int(meta_row["IS_ADULT"] or 0) if meta_row and "IS_ADULT" in meta_row.keys() else (1 if gbun == "adult" else 0)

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
    add_tag("AgeRating", "Adults Only 18+" if (is_adult == 1 or gbun == "adult") else "Everyone")

    return tostring(root, encoding="utf-8", xml_declaration=True)


def _load_download_tasks(con_l, gbun: str, title_filter: str | None, sub_filter: str | None):
    """
    미완료 회차를 TOON_IMG_CHANGE_COUNT 내림차순으로 정렬해 반환합니다.
    TRAP_SKIP에 등록된 (GBUN, TITLE, SUBTITLE)은 갱신 삭제되기 전까지 무조건 제외합니다.
    항목 형태: (series_key, raw_title, raw_sub, img_list, change_count)
    """
    con_l.execute(f"ATTACH DATABASE '{STATUS_DB}' AS s_db")
    tasks = []

    try:
        ep_query = (
            "SELECT e.SERIES_KEY, e.TITLE, e.SUBTITLE, e.IMAGES_JSON, e.IMG_COUNT, "
            "COALESCE(e.TOON_IMG_CHANGE_COUNT, 0) AS CHG_CNT "
            "FROM EPISODES e "
            "LEFT JOIN s_db.STATUS s ON e.TITLE = s.TITLE AND e.SUBTITLE = s.SUBTITLE "
            "WHERE e.EP_TYPE = ? AND (s.COMPLETE IS NULL OR s.COMPLETE != 'True') AND e.IMG_COUNT > 0 "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM s_db.TRAP_SKIP t "
            "  WHERE t.GBUN = e.EP_TYPE AND t.TITLE = e.TITLE AND t.SUBTITLE = e.SUBTITLE"
            ")"
        )
        ep_params = [gbun]
        if title_filter:
            ep_query += " AND e.TITLE LIKE ?"
            ep_params.append(f"%{title_filter}%")
        if sub_filter:
            ep_query += " AND e.SUBTITLE LIKE ?"
            ep_params.append(f"%{sub_filter}%")
        ep_query += " ORDER BY CHG_CNT DESC, e.TITLE ASC, e.SUBTITLE ASC"

        ep_rows = con_l.execute(ep_query, ep_params).fetchall()
        seen_keys = set()

        for r in ep_rows:
            s_key = r["SERIES_KEY"]
            raw_title = r["TITLE"]
            raw_sub = r["SUBTITLE"]
            chg_cnt = int(r["CHG_CNT"] or 0)
            seen_keys.add((raw_title, raw_sub))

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
                tasks.append((s_key, raw_title, raw_sub, img_list, chg_cnt))

        db_table = 'TOON' if gbun == 'adult' else 'TOON_NORMAL'
        flat_query = (
            f"SELECT a.TITLE, a.SUBTITLE, COALESCE(e.TOON_IMG_CHANGE_COUNT, 0) AS CHG_CNT FROM {db_table} a "
            f"LEFT JOIN s_db.STATUS s ON a.TITLE = s.TITLE AND a.SUBTITLE = s.SUBTITLE "
            f"LEFT JOIN EPISODES e ON e.EP_TYPE = ? AND e.TITLE = a.TITLE AND e.SUBTITLE = a.SUBTITLE "
            f"WHERE (s.COMPLETE IS NULL OR s.COMPLETE != 'True') AND a.TOTAL_COUNT > 0 "
            f"AND NOT EXISTS ("
            f"  SELECT 1 FROM s_db.TRAP_SKIP t "
            f"  WHERE t.GBUN = ? AND t.TITLE = a.TITLE AND t.SUBTITLE = a.SUBTITLE"
            f")"
        )
        flat_params = [gbun, gbun]
        if title_filter:
            flat_query += " AND a.TITLE LIKE ?"
            flat_params.append(f"%{title_filter}%")
        if sub_filter:
            flat_query += " AND a.SUBTITLE LIKE ?"
            flat_params.append(f"%{sub_filter}%")
        flat_query += " GROUP BY a.TITLE, a.SUBTITLE ORDER BY a.TITLE ASC, a.SUBTITLE ASC"

        fallback_items = []
        for t_title, t_sub, raw_chg in con_l.execute(flat_query, flat_params).fetchall():
            if (t_title, t_sub) in seen_keys:
                continue
            chg_row = con_l.execute(
                "SELECT SERIES_KEY, COALESCE(TOON_IMG_CHANGE_COUNT, 0) AS CHG_CNT "
                "FROM EPISODES WHERE EP_TYPE = ? AND TITLE = ? AND SUBTITLE = ? LIMIT 1",
                (gbun, t_title, t_sub),
            ).fetchone()
            s_key = chg_row["SERIES_KEY"] if chg_row else f"/{t_title}"
            chg_cnt = int(chg_row["CHG_CNT"] if chg_row else (raw_chg or 0))

            rows = con_l.execute(
                f"SELECT DISTINCT WEBTOON_IMAGE, WEBTOON_IMAGE_NUMBER FROM {db_table} "
                f"WHERE TITLE=? AND SUBTITLE=? ORDER BY WEBTOON_IMAGE_NUMBER ASC",
                (t_title, t_sub),
            ).fetchall()
            img_list = [(str(r[0]).strip(), int(r[1])) for r in rows if r[0]]
            if img_list:
                fallback_items.append((s_key, t_title, t_sub, img_list, chg_cnt))

        fallback_items.sort(key=lambda x: (-x[4], x[1], x[2]))
        tasks.extend(fallback_items)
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
    attempted_failed: set[tuple[str, str]],
):
    """현재 우선순위 기준으로 아직 실패 제외되지 않은 최상위 미완료 1건을 반환합니다."""
    tasks = _load_download_tasks(con_l, gbun, title_filter, sub_filter)
    for task in tasks:
        if (task[1], task[2]) not in attempted_failed:
            return task
    return None


# --- [4. 강화된 다운로드 엔진] ---
def down(compress, cbz, alldown, title_filter, sub_filter, gbun):
    lock_name = f"copytoon_{gbun}.lock"
    DB_DIR = os.path.dirname(STATUS_DB)
    LOCK_FILE = os.path.join(DB_DIR, lock_name)

    if os.path.exists(LOCK_FILE):
        log_and_print("⚠️ [중복 실행 방지] 이미 다운로드 엔진이 배경에서 가동 중입니다. 새로운 요청을 차단합니다.", "error")
        return

    try:
        with open(LOCK_FILE, "w") as f:
            f.write("running")
    except Exception as e:
        log_and_print(f"❌ Lock 파일 생성 실패: {e}", "error")
        return

    host_backoff = {}
    http_client = cffi_requests.Session() if HAS_CURL_CFFI else requests.Session()
    if not HAS_CURL_CFFI:
        http_client.headers.update(DEFAULT_HEADERS)

    try:
        logger.info(f"== [{gbun}] 다운로드 엔진 가동 ==")

        total, used, free = shutil.disk_usage(WEBTOON_PATH)
        free_gb = free // (2**30)

        if free_gb < 2:
            log_and_print(f"!!! [중단] 디스크 공간 부족: {free_gb}GB 남음", "error")
            return

        active_base_url = get_active_base_url()

        target_gbun_path = os.path.join(WEBTOON_PATH, gbun)
        os.makedirs(target_gbun_path, exist_ok=True)

        attempted_failed: set[tuple[str, str]] = set()

        while True:
            with get_list_db() as con_l:
                next_task = _fetch_next_download_task(
                    con_l=con_l,
                    gbun=gbun,
                    title_filter=title_filter,
                    sub_filter=sub_filter,
                    attempted_failed=attempted_failed,
                )

            if not next_task:
                break

            series_key, raw_title, raw_sub, img_list, chg_cnt = next_task
            t_title = raw_title
            t_title_clean = sanitize_filename(raw_title.replace(" ", "").strip())
            t_sub_clean = sanitize_filename(raw_sub.replace(" ", "").strip())
            formatted_sub = format_subtitle(t_sub_clean)

            try:
                log_and_print(f"작업 시작 : {t_title_clean} - {formatted_sub} (chg={chg_cnt})")

                cur_c = len(img_list)
                tar_c = cur_c

                log_and_print(f" -> [{gbun.upper()}] {t_title} {formatted_sub} ({cur_c}/{tar_c}, chg={chg_cnt})")

                if cur_c <= 0:
                    attempted_failed.add((raw_title, raw_sub))
                    continue

                f_path = os.path.join(target_gbun_path, t_title_clean, formatted_sub)
                os.makedirs(f_path, exist_ok=True)

                episode_complete_ready = True
                trap_count = 0
                failed_count = 0

                for raw_img_url, img_num in img_list:
                    img_url = resolve_image_url(raw_img_url, active_base_url)
                    img_file = os.path.join(f_path, f"{int(img_num):03d}.jpg")
                    host = urlparse(img_url).netloc
                    success = False

                    if os.path.exists(img_file) and os.path.getsize(img_file) > 0:
                        is_trap, dhash_hex, min_dist = is_trap_image(img_file)
                        if is_trap:
                            trap_count += 1
                            episode_complete_ready = False
                            log_and_print(
                                f"  🚫 [{gbun}] {t_title} - {formatted_sub} 트랩 감지 ({int(img_num):03d}.jpg, "
                                f"dHash={dhash_hex}, dist={min_dist}) -> 미완료 처리",
                                "warning",
                            )
                            try:
                                os.remove(img_file)
                            except Exception:
                                pass
                        else:
                            success = True
                    else:
                        max_attempts = 5
                        for attempt in range(max_attempts):
                            if host in host_backoff and host_backoff[host] > 0:
                                time.sleep(min(host_backoff[host], 5.0))
                            try:
                                if HAS_CURL_CFFI:
                                    r = http_client.get(
                                        img_url,
                                        headers=DEFAULT_HEADERS,
                                        impersonate="chrome124",
                                        timeout=20,
                                    )
                                else:
                                    r = http_client.get(img_url, timeout=20)

                                if r.status_code == 200 and len(r.content) > 0:
                                    with open(img_file, 'wb') as f:
                                        f.write(r.content)

                                    is_trap, dhash_hex, min_dist = is_trap_image(img_file)
                                    if is_trap:
                                        trap_count += 1
                                        episode_complete_ready = False
                                        log_and_print(
                                            f"  🚫 [{gbun}] {t_title} - {formatted_sub} 트랩 감지 ({int(img_num):03d}.jpg, "
                                            f"dHash={dhash_hex}, dist={min_dist}) -> 미완료 처리",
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
                                else:
                                    wait_sec = min(1.5 * (2 ** attempt), 10.0)
                                    log_and_print(
                                        f"  - [{gbun}] {t_title} - {formatted_sub} "
                                        f"[시도 {attempt + 1}/{max_attempts}] 다운로드 실패 ({int(img_num):03d}.jpg): HTTP {r.status_code}"
                                    )
                                    if r.status_code == 404:
                                        episode_complete_ready = False
                                    time.sleep(wait_sec)
                            except Exception as e:
                                err_msg = str(e)
                                is_reset = "reset" in err_msg.lower() or "104" in err_msg or "35)" in err_msg
                                if is_reset:
                                    host_backoff[host] = min(host_backoff.get(host, 0.5) + 0.5, 3.0)
                                wait_sec = min(1.5 * (2 ** attempt), 10.0)
                                log_and_print(
                                    f"  - [{gbun}] {t_title} - {formatted_sub} "
                                    f"[시도 {attempt + 1}/{max_attempts}] 에러 발생 ({int(img_num):03d}.jpg): {e}"
                                )
                                time.sleep(wait_sec)

                    if not success:
                        failed_count += 1
                        episode_complete_ready = False
                        log_and_print(f"!!! [최종 실패] 이미지 URL 확인 필요: {int(img_num):03d}.jpg")
                        log_and_print(f" [{gbun}] {t_title} - {formatted_sub} URL: {img_url}", "error")

                actual_files = [
                    f for f in os.listdir(f_path)
                    if os.path.isfile(os.path.join(f_path, f)) and os.path.getsize(os.path.join(f_path, f)) > 0
                ]

                if not episode_complete_ready or failed_count > 0 or trap_count > 0 or len(actual_files) < tar_c:
                    if trap_count > 0:
                        with get_status_db() as con_t:
                            con_t.execute(
                                """
                                INSERT INTO TRAP_SKIP (GBUN, TITLE, SUBTITLE, BLOCKED_CHG_COUNT, UPDATED_AT)
                                VALUES (?, ?, ?, ?, ?)
                                ON CONFLICT(GBUN, TITLE, SUBTITLE) DO UPDATE SET
                                    BLOCKED_CHG_COUNT = MAX(TRAP_SKIP.BLOCKED_CHG_COUNT, EXCLUDED.BLOCKED_CHG_COUNT),
                                    UPDATED_AT = EXCLUDED.UPDATED_AT
                                """,
                                (gbun, raw_title, raw_sub, int(chg_cnt or 0), datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                            )
                            con_t.commit()
                    log_and_print(
                        f"-> [{gbun}] {t_title} - {formatted_sub} [미완료 보류] "
                        f"정상={len(actual_files)}/{tar_c}, 실패={failed_count}, 트랩={trap_count}"
                    )
                    attempted_failed.add((raw_title, raw_sub))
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
                        gbun=gbun,
                        series_key=series_key,
                        raw_title=raw_title,
                        formatted_sub=formatted_sub,
                        page_count=len(actual_files),
                    )

                is_compression_success = True

                if str(compress) == '1':
                    ext = ".cbz" if str(cbz) == '1' else ".zip"
                    parent_dir = os.path.dirname(f_path)
                    z_name = os.path.join(parent_dir, f"{formatted_sub}{ext}")
                    temp_z_name = z_name + ".tmp"

                    max_retries = 3
                    is_valid_zip = False

                    for retry_attempt in range(1, max_retries + 1):
                        if os.path.exists(temp_z_name):
                            try:
                                os.remove(temp_z_name)
                            except:
                                pass

                        try:
                            log_and_print(f"   📦 [{gbun}] 압축 진행 중... (시도 {retry_attempt}/{max_retries})")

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
                                        logger.error(f"⚠️ [{gbun}] {t_title} - {file} 파일이 0바이트라 압축에서 제외됨")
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
                            log_and_print(f"-> [{gbun}] {t_title} - {formatted_sub} ComicInfo.xml 포함 및 무결성 검수 통과 완료 (원본 정리)")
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
                        con_s.commit()
                    with get_list_db() as con_done:
                        con_done.execute(
                            "UPDATE EPISODES SET COMPLETE = 'True' WHERE EP_TYPE = ? AND TITLE = ? AND SUBTITLE = ?",
                            (gbun, raw_title, raw_sub),
                        )
                        con_done.commit()
                    log_and_print(f"-> [{gbun}] {t_title} - {formatted_sub} DB등록 완료")
                else:
                    log_and_print(f"-> [{gbun}] {t_title} - {formatted_sub} 검증 실패로 인해 이번 주기 DB 완료 등록 보류")
                    attempted_failed.add((raw_title, raw_sub))

            except Exception as loop_e:
                logger.error(f"회차 처리 중 오류 [{gbun}] {t_title} - {raw_sub} : {loop_e}")
                attempted_failed.add((raw_title, raw_sub))

        logger.info(f"== [{gbun}] 다운로드 엔진 완료 ==")

    except Exception as e:
        logger.error(f"Down Error: {e}")

    finally:
        try:
            http_client.close()
        except Exception:
            pass
        if os.path.exists(LOCK_FILE):
            try:
                os.remove(LOCK_FILE)
                log_and_print("🧹 엔진 가동 안정화 종료 및 Lock 파일 해제 완료.")
            except Exception as remove_e:
                logger.error(f"Lock 파일 제거 실패: {remove_e}")


# --- [5. 웹 라우트] ---
@webtoon.route('/')
def index():
    if not session.get('logFlag'):
        return redirect(url_for('main.index'))
    bot_token = sync_bot_token_between_file_and_db()
    chat_id = get_config('chat_id')
    return render_template('webtoon.html', gbun='adult', bot_token=bot_token, chat_id=chat_id)


@webtoon.route('index_list')
def index_list():
    gbun, search, page = request.args.get('gbun', 'adult'), request.args.get('search', '').strip(), request.args.get('page', type=int, default=1)
    table = 'TOON' if gbun == 'adult' else 'TOON_NORMAL'
    with get_list_db() as con:
        cur = con.cursor()
        cur.execute(f"SELECT name FROM sqlite_master WHERE type='table' AND name='{table}'")
        if not cur.fetchone():
            return render_template('webtoon_list.html', wow=[], pagination=None, gbun=gbun)

        where, param = ("WHERE TITLE LIKE ?", [f"%{search}%"]) if search else ("", [])

        query = f"""
            SELECT
                TITLE,
                SUBTITLE,
                TOTAL_COUNT,
                COUNT(DISTINCT WEBTOON_IMAGE_NUMBER) as CURRENT_COUNT
            FROM {table}
            {where}
            GROUP BY TITLE, SUBTITLE
            ORDER BY TITLE ASC
            LIMIT 15 OFFSET {(page-1)*15}
        """
        cur.execute(query, param)
        wow = cur.fetchall()

        cur.execute(f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} {where} GROUP BY TITLE, SUBTITLE)", param)
        total = cur.fetchone()[0]

    pagination = Pagination(page=page, total=total, per_page=15, bs_version=4, add_args={'gbun': gbun, 'search': search})
    return render_template('webtoon_list.html', wow=wow, pagination=pagination, gbun=gbun, search=search)


@webtoon.route('/alim_list')
def alim_list():
    try:
        def get_db_data(table_name, gbun):
            with get_list_db() as con:
                con.execute(f"ATTACH DATABASE '{STATUS_DB}' AS s_db")
                try:
                    rows = con.execute(
                        f"""
                        SELECT
                            a.TITLE AS TITLE,
                            a.SUBTITLE AS SUBTITLE,
                            COALESCE(MAX(a.TOTAL_COUNT), 0) AS TOTAL_COUNT,
                            COUNT(DISTINCT a.WEBTOON_IMAGE_NUMBER) AS CURRENT_COUNT,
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
            details = []

            for r in rows:
                is_done = int(r["IS_DONE"] or 0) == 1
                is_trap = int(r["IS_TRAP"] or 0) == 1
                cur_cnt = int(r["CURRENT_COUNT"] or 0)
                tot_cnt = int(r["TOTAL_COUNT"] or 0)

                if is_done:
                    completed_cnt += 1
                else:
                    failed_cnt += 1
                    status_label = "트랩 실패/보류" if is_trap else "미완료/실패"
                    details.append({
                        "TITLE": r["TITLE"],
                        "SUBTITLE": r["SUBTITLE"],
                        "TOTAL_COUNT": tot_cnt,
                        "CURRENT_COUNT": cur_cnt,
                        "STATUS_LABEL": status_label,
                    })

            summary = {
                "FAILED": failed_cnt,
                "COMPLETED": completed_cnt,
                "TOTAL": len(rows),
            }
            return summary, details

        adult_sum, adult_list = get_db_data('TOON', 'adult')
        normal_sum, normal_list = get_db_data('TOON_NORMAL', 'normal')

        return render_template(
            'webtoon_alim_list.html',
            adult=adult_sum,
            adult_list=adult_list,
            normal=normal_sum,
            normal_list=normal_list,
        )
    except Exception as e:
        logger.error(f"다운로드 현황판 로드 에러: {e}")
        return render_template('webtoon_alim_list.html', adult=None, normal=None)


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
@webtoon.route('db_list_reset')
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
    threading.Thread(target=down, args=(request.args.get('compress','1'), request.args.get('cbz','1'), 'True', request.args.get('title'), request.args.get('subtitle'), request.args.get('gbun','adult'))).start()
    return "<script>alert('다운로드 시작'); history.back();</script>"


@webtoon.route('webtoon_list_sync')
def start_sync_route():
    bot_token = request.args.get('bot_token')
    chat_id = request.args.get('chat_id')
    if bot_token and bot_token.strip():
        clean_token = bot_token.strip()
        set_config('bot_token', clean_token)
        save_bot_token_to_file(clean_token)
    if chat_id:
        set_config('chat_id', chat_id)

    t_str = request.args.get('start_time', '*/5 * * * *')
    scheduler.add_job(tel_send_message, trigger=CronTrigger.from_crontab(t_str),
                      id='webtoon_list_sync', args=[None], replace_existing=True)
    return redirect(url_for('webtoon.index'))


@webtoon.route('webtoon_down_start')
def start_down_route():
    t_str, gbun = request.args.get('start_time', '*/5 * * * *'), request.args.get('gbun', 'adult')
    scheduler.add_job(down, trigger=CronTrigger.from_crontab(t_str), id=f"auto_down_{gbun}", args=[request.args.get('compress','1'), request.args.get('cbz','1'), 'True', None, None, gbun], replace_existing=True, max_instances=1)
    return redirect(url_for('webtoon.index'))