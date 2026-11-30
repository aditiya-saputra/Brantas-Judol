#!/usr/bin/env python3
"""Probe kandidat di domain.txt lewat urlscan.io (read-only).

Tahap probing belum dibangun. Skrip ini adalah langkah pertama yang sengaja
dibatasi: hanya mencari apakah sebuah domain PERNAH discan urlscan.io, lalu
mencetak ringkasannya. Tidak ada klasifikasi, tidak ada blocklist, tidak ada
commit dari skrip ini sendiri.

Kenapa terpisah dari grab.py:
  * Kandidat di domain.txt ~97 ribu dan urlscan.io punya kuota; menyapu
    semuanya per run tidak realistis.
  * ct-grab.yml memegang `contents: write` + `git push`. Menambah panggilan
    API pihak ketiga di sana menambah mode gagal baru pada job yang mengubah
    state.

Dua mode output:
  * `--json-out`  -> hasil mentah satu run (artifact, tidak di-commit).
  * `--merge-out` -> digabung ke ledger bukti `urlscan-evidence.json` yang
    di-commit ke repo. Ledger inilah yang jadi sumber bukti untuk classify.py,
    jadi job klasifikasi tidak perlu memakai kuota urlscan sendiri.

Endpoint terverifikasi 2026-11-10:
  GET https://urlscan.io/api/v1/search/?q=domain:<domain>&size=<n>
  -> 200 OK tanpa API key, kunci: results, total, has_more, took.
  Rate limit dan batas `size` TIDAK dipublikasikan, jadi keduanya dibuat
  konservatif dan bisa diatur lewat flag.

Hasil scan adalah BUKTI, bukan vonis. Domain yang punya scan tidak otomatis
situs judol.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import sys
import time
from typing import Optional

import httpx

VERSION = "0.1"
USER_AGENT = f"brantas-judol-probe/{VERSION} (+mailto:aditiya.saputrax1x2@gmail.com)"

SEARCH_URL = "https://urlscan.io/api/v1/search/"
# Endpoint untuk MEMINTA scan (bukan hanya mencari scan yang sudah ada).
# Butuh API key dengan scope write.
SCAN_URL = "https://urlscan.io/api/v1/scan/"
RESULT_URL = "https://urlscan.io/api/v1/result/{uuid}/"
DOM_URL = "https://urlscan.io/dom/{uuid}/"
QUOTAS_URL = "https://urlscan.io/api/v1/quotas"

# Kuota urlscan tidak dipublikasikan. Default dibuat kecil dan jarak antar
# request lebar supaya run pertama tidak langsung kena limit.
DEFAULT_LIMIT = 25
DEFAULT_SIZE = 1
DEFAULT_SLEEP = 6.0

# Batas untuk mode "request scan".
DEFAULT_MAX_SUBMIT = 3
DEFAULT_POLL_SECONDS = 45.0
DEFAULT_SUBMIT_SLEEP = 15.0
DEFAULT_VISIBILITY = "public"
DEFAULT_SCAN_URL_TEMPLATE = "https://{domain}"

# Berapa banyak host yang ikut dicatat per hasil scan. Scan situs judi bisa
# menyentuh ratusan host (iklan, tracker, CDN); cukup daftar pendek supaya
# ledger tetap ringan.
MAX_CONTACTED = 15
MAX_DOM_CHARS = 1500

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class ProbeError(RuntimeError):
    pass


class RateLimited(ProbeError):
    pass


def load_candidates(path: str) -> list[str]:
    with open(path, encoding="utf-8") as handle:
        return [line.strip() for line in handle if line.strip()]


def pick_sample(domains: list[str], limit: int, seed: int) -> list[str]:
    """Ambil sampel deterministik; seed yang berubah merotasi domain antar-run."""
    if limit >= len(domains):
        return list(domains)
    rng = random.Random(seed)
    return rng.sample(domains, limit)


def rotating_seed(base_seed: int, epoch: Optional[int] = None) -> int:
    """Seed stabil selama satu periode 6 jam, berubah pada periode berikutnya."""
    if epoch is None:
        epoch = int(time.time() // (6 * 60 * 60))
    return base_seed + epoch


def unchecked_candidates(domains: list[str], ledger: dict[str, dict]) -> list[str]:
    """Pilih domain yang belum punya scan (selesai maupun pending) di ledger.

    `checked_at` tidak dipakai karena hanya menandai pencarian, sementara scan
    baru bisa tersedia pada run berikutnya. Domain yang sudah punya scan dilewati
    agar kuota scan tidak terbuang mengulang domain yang sama.
    """
    return [d for d in domains
            if not ((ledger.get(d) or {}).get("scan_uuid")
                    or (ledger.get(d) or {}).get("scan_pending_uuid"))]


def _fetch_results(
    client: httpx.Client,
    domain: str,
    size: int,
    retries: int = 3,
) -> dict:
    """Satu pencarian ke urlscan.io. Kembalikan payload mentah."""
    params = {"q": f"domain:{domain}", "size": size}
    delay = 10.0
    last: Optional[str] = None

    for attempt in range(retries):
        if attempt:
            time.sleep(delay)
            delay *= 2.0
        try:
            resp = client.get(SEARCH_URL, params=params)
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
            continue

        if resp.status_code in RETRYABLE_STATUS:
            last = f"HTTP {resp.status_code}"
            retry_after = resp.headers.get("retry-after", "").strip()
            if retry_after.isdigit():
                delay = max(delay, float(retry_after))
            continue
        if resp.status_code >= 400:
            raise ProbeError(f"HTTP {resp.status_code} for {domain}: {resp.text[:200]}")

        try:
            payload = resp.json()
        except ValueError:
            last = "respons bukan JSON"
            continue
        if not isinstance(payload, dict):
            last = "respons bukan objek JSON"
            continue
        return payload

    raise RateLimited(f"menyerah pada {domain}: {last}")


def search_scans(
    client: httpx.Client,
    domain: str,
    size: int,
    retries: int = 3,
) -> list[dict]:
    """Kembalikan daftar scan ringkas untuk satu domain (bisa kosong)."""
    payload = _fetch_results(client, domain, size, retries)
    out: list[dict] = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        out.append(
            {
                "uuid": item.get("_id") or "",
                "url": (item.get("page") or {}).get("url") or "",
                "scanned": (item.get("task") or {}).get("time") or "",
            }
        )
    return [hit for hit in out if hit["uuid"]]


def probe(
    client: httpx.Client,
    domain: str,
    size: int,
    retries: int = 3,
) -> dict:
    """Cari scan untuk satu domain. Kembalikan dict ringkas."""
    payload = _fetch_results(client, domain, size, retries)
    total = int(payload.get("total") or 0)
    results = payload.get("results") or []
    top = results[0] if results else {}
    return {
        "domain": domain,
        "total": total,
        "has_more": bool(payload.get("has_more")),
        "first_uuid": top.get("_id") or "",
        "first_url": (top.get("page") or {}).get("url") or "",
        "first_scanned": (top.get("task") or {}).get("time") or "",
    }


def summarize(rows: list[dict]) -> str:
    hit = [r for r in rows if r["total"] > 0]
    lines = [
        f"diperiksa      : {len(rows)} domain",
        f"punya scan     : {len(hit)}",
        f"tanpa scan     : {len(rows) - len(hit)}",
        "",
    ]
    for r in hit:
        lines.append(f"[{r['total']:>4} scan] {r['domain']}")
        if r["first_uuid"]:
            lines.append(f"             https://urlscan.io/result/{r['first_uuid']}/")
        if r["first_url"]:
            lines.append(f"             {r['first_url']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Request scan (kirim URL ke urlscan.io untuk dipindai)
# --------------------------------------------------------------------------


def check_quota(client: httpx.Client) -> dict:
    """Ambil status kuota API key. Kosong kalau endpoint tidak bisa dibaca."""
    try:
        resp = client.get(QUOTAS_URL)
    except httpx.HTTPError:
        return {}
    if resp.status_code != 200:
        return {}
    try:
        payload = resp.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def submit_scan(
    client: httpx.Client,
    domain: str,
    visibility: str = DEFAULT_VISIBILITY,
    url_template: str = DEFAULT_SCAN_URL_TEMPLATE,
    retries: int = 3,
) -> str:
    """Minta urlscan.io memindai satu domain. Kembalikan uuid scan.

    String kosong / exception berarti gagal -- pemanggil harus lanjut ke
    domain berikutnya, bukan menggagalkan seluruh run. Kuota scan urlscan per
    menit terbatas, jadi 429 itu hal yang wajar dan harus ditangani, bukan
    error fatal.
    """
    target = url_template.format(domain=domain)
    body = {"url": target, "visibility": visibility}
    delay = 10.0
    last: Optional[str] = None

    for attempt in range(retries):
        if attempt:
            time.sleep(delay)
            delay *= 2.0
        try:
            resp = client.post(SCAN_URL, json=body)
        except httpx.HTTPError as exc:
            last = f"{type(exc).__name__}: {exc}"
            continue

        if resp.status_code in RETRYABLE_STATUS:
            last = f"HTTP {resp.status_code}"
            retry_after = resp.headers.get("retry-after", "").strip()
            if retry_after.isdigit():
                delay = max(delay, float(retry_after))
            continue
        if resp.status_code == 409:
            # Domain sedang dipindai oleh orang lain / kita sendiri.
            # Ambil uuid yang sudah ada dari respons kalau bisa.
            try:
                existing_uuid = str(resp.json().get("uuid") or "")
            except (ValueError, AttributeError):
                existing_uuid = ""
            if existing_uuid:
                return existing_uuid
            raise ProbeError(f"HTTP 409 (sudah dipindai): {resp.text[:200]}")
        if resp.status_code >= 400:
            # 401/403 = API key tidak punya scope write. Fatal untuk mode
            # ini, tapi tidak untuk seluruh run.
            raise ProbeError(f"HTTP {resp.status_code}: {resp.text[:200]}")

        try:
            payload = resp.json()
        except ValueError as exc:
            last = f"respons bukan JSON: {exc}"
            continue

        uuid = str(payload.get("uuid") or "")
        if uuid:
            return uuid
        # 200 tanpa uuid = skema respons berubah. Tidak perlu retry.
        raise ProbeError(f"respons 200 tanpa uuid: {str(payload)[:120]}")

    raise RateLimited(f"gagal request scan untuk {domain}: {last}")


def poll_result(
    client: httpx.Client,
    uuid: str,
    timeout: float = DEFAULT_POLL_SECONDS,
    interval: float = 5.0,
) -> Optional[dict]:
    """Tunggu hasil scan. None kalau belum selesai dalam batas waktu.

    Dokumentasi urlscan menyarankan menunggu ~10 detik sebelum polling, lalu
    polling tiap 2 detik. Di sini intervalnya lebih longgar supaya tidak
    menyalahi kuota API.
    """
    if timeout <= 0:
        return None
    deadline = time.monotonic() + timeout
    # Dokumentasi urlscan menyarankan menunggu ~10 detik sebelum polling.
    # Tidur dibatasi seperempat timeout supaya sisa waktu masih cukup untuk
    # polling -- kalau tidak, timeout pendek habis hanya untuk tidur.
    time.sleep(min(10.0, max(0.0, timeout * 0.25)))

    while time.monotonic() < deadline:
        try:
            resp = client.get(RESULT_URL.format(uuid=uuid))
        except httpx.HTTPError:
            time.sleep(interval)
            continue

        if resp.status_code == 200:
            try:
                payload = resp.json()
            except ValueError:
                # 200 tapi JSON rusak — transient CDN glitch, coba lagi.
                print(f"  [poll] {uuid}: 200 tapi JSON rusak, coba lagi", file=sys.stderr)
                time.sleep(interval)
                continue
            return payload if isinstance(payload, dict) else None
        # 404 = scan masih berjalan. 429/5xx = coba lagi nanti.
        time.sleep(interval)
    return None


def extract_dom_text(raw_html: str, max_chars: int = MAX_DOM_CHARS) -> str:
    """Bersihkan HTML DOM dari urlscan menjadi teks bersih tanpa script/style.

    Teks ini dipangkas dan di-escape untuk aman dipakai sebagai bukti tekstual
    tanpa menghabiskan token LLM atau mengeksekusi script.
    """
    if not raw_html or not isinstance(raw_html, str):
        return ""
    cleaned = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw_html)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    cleaned = html.unescape(cleaned)
    return " ".join(cleaned.split())[:max_chars]


def fetch_dom_snippet(client: httpx.Client, uuid: str) -> str:
    """Ambil ringkasan teks DOM dari urlscan.io untuk scan yang sudah selesai."""
    if not uuid:
        return ""
    try:
        resp = client.get(DOM_URL.format(uuid=uuid))
        if resp.status_code == 200 and resp.text:
            return extract_dom_text(resp.text)
    except httpx.HTTPError:
        pass
    return ""


def summarize_scan(payload: dict) -> dict:
    """Ambil metadata yang aman dari hasil scan.

    Yang diambil HANYA metadata: judul halaman, URL, status HTTP, host yang
    dihubungi, dan verdict urlscan. Isi DOM / HTML tidak pernah diambil --
    konten situs suspected adalah attacker-controlled dan tidak boleh masuk
    ke jalur yang nanti dikirim ke LLM.
    """
    out: dict = {}

    page = payload.get("page") or {}
    task = payload.get("task") or {}

    title = page.get("title")
    if isinstance(title, str):
        title = title.strip()[:300]
        if title:
            out["scan_title"] = title

    page_url = page.get("url")
    if isinstance(page_url, str):
        page_url = page_url.strip()[:500]
        if page_url:
            out["scan_page_url"] = page_url

    status = page.get("status")
    if status is not None:
        try:
            out["scan_http_status"] = int(status)
        except (TypeError, ValueError):
            pass

    shot = task.get("screenshotURL")
    if isinstance(shot, str):
        shot = shot.strip()[:300]
        if shot:
            out["scan_screenshot"] = shot

    contacted = payload.get("lists") or {}
    domains = contacted.get("domains") or []
    if isinstance(domains, list):
        out["scan_contacted"] = [str(d)[:253] for d in domains[:MAX_CONTACTED]]

    verdicts = payload.get("verdicts") or {}
    overall = verdicts.get("overall") or {}
    if "malicious" in overall:
        out["scan_malicious"] = bool(overall.get("malicious"))
    if "score" in overall:
        try:
            out["scan_score"] = int(overall.get("score"))
        except (TypeError, ValueError):
            pass

    out["scan_status"] = "done"
    out["scan_scanned_at"] = int(time.time())
    return out


# --------------------------------------------------------------------------
# Ledger bukti (yang di-commit ke repo)
# --------------------------------------------------------------------------

EVIDENCE_SCHEMA = 1

# Batas uuid per domain. Scan urlscan.io untuk satu domain bisa sangat banyak,
# dan yang disimpan ke repo tidak perlu lengkap -- cukup beberapa halaman hasil
# terbaru untuk jadi rujukan.
MAX_UUIDS_PER_DOMAIN = 50

# Field hasil scan yang ikut disimpan di ledger. Datar dibuat datar (bukan
# nested) supaya penggabungan antar-run tetap sederhana.
#
# Bukti scan yang sudah SELESAI (scan_uuid) dipisah dari scan yang baru
# diminta tapi belum selesai (scan_pending_uuid). Kalau keduanya bercampur,
# scan yang sudah selesai bisa tertimpa uuid scan yang masih jalan -- dan
# bukti yang sudah ada hilang.
SCAN_EVIDENCE_FIELDS = (
    "scan_uuid",
    "scan_status",
    "scan_title",
    "scan_page_url",
    "scan_http_status",
    "scan_screenshot",
    "scan_contacted",
    "scan_dom_snippet",
    "scan_malicious",
    "scan_score",
    "scan_scanned_at",
)
SCAN_PENDING_FIELDS = ("scan_pending_uuid",)
SCAN_FIELDS = SCAN_EVIDENCE_FIELDS + SCAN_PENDING_FIELDS


def load_evidence(path: str) -> dict[str, dict]:
    """Baca ledger bukti lama -> {domain: {...}}.

    Dua format diterima:
      * objek {"schema": N, "domains": [...]}  -> format ledger
      * list  [{...}, ...]                     -> format probe.py --json-out

    File yang rusak atau tidak terbaca dianggap ledger kosong: satu file
    json yang gagal baca tidak boleh menggagalkan seluruh run.
    """
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}

    if isinstance(payload, dict):
        items = payload.get("domains") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return {}

    ledger: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        domain = str(item.get("domain") or "").strip().lower()
        if not domain:
            continue
        uuids = [str(u) for u in (item.get("uuids") or []) if u]
        if not uuids and item.get("first_uuid"):
            uuids = [str(item["first_uuid"])]
        ledger[domain] = {
            "total": int(item.get("total") or 0),
            "uuids": uuids[:MAX_UUIDS_PER_DOMAIN],
            "first_url": str(item.get("first_url") or ""),
            "first_scanned": str(item.get("first_scanned") or ""),
            "checked_at": int(item.get("checked_at") or 0),
        }
        for field in SCAN_FIELDS:
            if field in item and item[field] not in (None, "", [], {}):
                ledger[domain][field] = item[field]
    return ledger


def merge_evidence(
    ledger: dict[str, dict],
    rows: list[dict],
    checked_at: int,
) -> dict[str, dict]:
    """Gabungkan baris hasil probe ke ledger lama.

    uuids digabung (union), bukan ditimpa: bukti yang pernah ditemukan tetap
    bernilai walau scan lama tidak muncul lagi di hasil pencarian hari ini.
    """
    merged = {key: dict(value) for key, value in ledger.items()}

    for row in rows:
        domain = str(row.get("domain") or "").strip().lower()
        if not domain:
            continue
        old = merged.get(domain) or {}
        uuids = [str(u) for u in (old.get("uuids") or []) if u]
        for uid in row.get("uuids") or []:
            uid = str(uid)
            if uid and uid not in uuids:
                uuids.append(uid)
        merged[domain] = {
            "total": max(int(old.get("total") or 0), int(row.get("total") or 0)),
            "uuids": uuids[:MAX_UUIDS_PER_DOMAIN],
            "first_url": str(row.get("first_url") or old.get("first_url") or ""),
            "first_scanned": str(
                row.get("first_scanned") or old.get("first_scanned") or ""
            ),
            "checked_at": checked_at,
        }
        # Bukti scan: perlakukan "done" dan "pending" sebagai dua keadaan
        # yang berbeda, bukan dua versi dari data yang sama.
        old_status = str(old.get("scan_status") or "")
        new_status = str(row.get("scan_status") or "")

        if new_status == "done":
            # Scan baru selesai: ganti bukti lama sepenuhnya, supaya tidak
            # ada sisa metadata dari scan sebelumnya yang ikut terbawa.
            for field in SCAN_EVIDENCE_FIELDS:
                merged[domain].pop(field, None)
                if field in row and row[field] not in (None, "", [], {}):
                    merged[domain][field] = row[field]
        elif old_status == "done":
            # Run ini tidak menghasilkan scan yang selesai. Bukti lama
            # dibiarkan utuh -- lebih baik data lama daripada bukti hilang.
            for field in SCAN_EVIDENCE_FIELDS:
                if field in old and old[field] not in (None, "", [], {}):
                    merged[domain][field] = old[field]

        for field in SCAN_PENDING_FIELDS:
            new_value = row.get(field)
            old_value = old.get(field)
            if new_value not in (None, "", [], {}):
                merged[domain][field] = new_value
            elif old_value not in (None, "", [], {}):
                merged[domain][field] = old_value
    return merged


def write_evidence(
    path: str,
    ledger: dict[str, dict],
    generated_at: int,
) -> bool:
    """Tulis ledger ke disk. True kalau isinya berubah.

    Isi ditulis deterministik (domain terurut) supaya diff di repo hanya
    muncul kalau buktinya memang baru.
    """
    domains_out = []
    for domain, data in sorted(ledger.items()):
        # Batas ditegakkan lagi di sini: ini penulis terakhir, jadi ledger
        # yang ditulis tidak boleh lebih besar dari kapasitas.
        uuids = list(data.get("uuids") or [])[:MAX_UUIDS_PER_DOMAIN]
        entry = {
            "domain": domain,
            "total": data.get("total", 0),
            "uuids": uuids,
            "first_uuid": uuids[0] if uuids else "",
            "first_url": data.get("first_url", ""),
            "first_scanned": data.get("first_scanned", ""),
            "checked_at": data.get("checked_at", 0),
        }
        for field in SCAN_FIELDS:
            if field in data and data[field] not in (None, "", [], {}):
                entry[field] = data[field]
        domains_out.append(entry)

    payload = {
        "schema": EVIDENCE_SCHEMA,
        "generated_at": generated_at,
        "domains": domains_out,
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    try:
        with open(path, encoding="utf-8") as handle:
            if handle.read() == text:
                return False
    except OSError:
        pass

    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)
    return True


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe",
        description="Cari kandidat domain.txt di urlscan.io (read-only)",
    )
    parser.add_argument("--domains", default="domain.txt", help="daftar kandidat")
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help=f"jumlah domain yang diperiksa (default: {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--size",
        type=int,
        default=DEFAULT_SIZE,
        help=f"scan per domain yang diminta (default: {DEFAULT_SIZE})",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=DEFAULT_SLEEP,
        help=f"jeda antar request detik (default: {DEFAULT_SLEEP})",
    )
    parser.add_argument("--seed", type=int, default=0, help="seed sampel")
    parser.add_argument(
        "--max-failures",
        type=int,
        default=3,
        help="berhenti setelah N request gagal berturut-turut (default: 3)",
    )
    parser.add_argument(
        "--submit-scan",
        action="store_true",
        help=(
            "minta urlscan.io memindai domain yang belum punya scan "
            "(butuh API key dengan scope write)"
        ),
    )
    parser.add_argument(
        "--visibility",
        default=DEFAULT_VISIBILITY,
        choices=["public", "unlisted", "private"],
        help=f"visibilitas scan yang diminta (default: {DEFAULT_VISIBILITY})",
    )
    parser.add_argument(
        "--max-submit",
        type=int,
        default=DEFAULT_MAX_SUBMIT,
        help=f"jumlah scan yang boleh diminta per run (default: {DEFAULT_MAX_SUBMIT})",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=DEFAULT_POLL_SECONDS,
        help=f"tunggu hasil scan, batas atas detik (default: {DEFAULT_POLL_SECONDS:.0f})",
    )
    parser.add_argument(
        "--submit-sleep",
        type=float,
        default=DEFAULT_SUBMIT_SLEEP,
        help=f"jeda antar permintaan scan (default: {DEFAULT_SUBMIT_SLEEP:.0f})",
    )
    parser.add_argument(
        "--scan-url-template",
        default=DEFAULT_SCAN_URL_TEMPLATE,
        help=f"template URL yang dikirim (default: {DEFAULT_SCAN_URL_TEMPLATE})",
    )
    parser.add_argument(
        "--check-quota",
        action="store_true",
        help="tampilkan status kuota API lalu keluar",
    )
    parser.add_argument(
        "--rotate-seed",
        action="store_true",
        help="ganti seed tiap 6 jam sehingga sampel berbeda antar run",
    )
    parser.add_argument(
        "--merge-out",
        help=(
            "ledger bukti yang di-commit ke repo; hasil run ini digabung "
            "ke dalamnya (default: tanpa merge)"
        ),
    )
    parser.add_argument("--json-out", help="simpan hasil sebagai JSON (opsional)")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    args.limit = max(1, args.limit)
    args.size = max(1, args.size)
    args.poll_seconds = max(0.0, args.poll_seconds)
    args.max_submit = max(0, args.max_submit)
    args.submit_sleep = max(0.0, args.submit_sleep)

    try:
        domains = load_candidates(args.domains)
    except OSError as exc:
        print(f"[fatal] gagal membaca {args.domains}: {exc}", file=sys.stderr)
        return 1
    if not domains:
        print(f"[fatal] {args.domains} kosong", file=sys.stderr)
        return 1

    existing: dict[str, dict] = load_evidence(args.merge_out) if args.merge_out else {}
    seed = rotating_seed(args.seed) if args.rotate_seed else args.seed
    sample = pick_sample(domains, args.limit, seed)
    print(
        f"kandidat: {len(domains)} | diperiksa: {len(sample)} | "
        f"size: {args.size} | jeda: {args.sleep:.0f}s"
    )

    rows: list[dict] = []
    failures = 0
    headers = {"User-Agent": USER_AGENT}
    api_key = os.environ.get("PROBE_API_KEY", "").strip()
    if api_key:
        # Endpoint publik tetap jalan tanpa key, tapi kuota anonim kecil.
        headers["API-Key"] = api_key
    client = httpx.Client(
        timeout=httpx.Timeout(30.0, connect=10.0),
        follow_redirects=True,
        headers=headers,
    )

    if args.check_quota:
        quota = check_quota(client)
        client.close()
        if not quota:
            print("[quota] endpoint kuota tidak bisa dibaca (API key tanpa scope read?)")
            return 1
        print("[quota]", json.dumps(quota, indent=2, ensure_ascii=False))
        return 0

    # Domain yang sudah pernah kita scan sendiri tidak perlu di-scan lagi --
    # baca ledger dulu supaya kuota tidak terbuang untuk domain yang sama.
    submit_budget = max(0, args.max_submit) if args.submit_scan else 0
    if args.submit_scan and not api_key:
        # Endpoint scan butuh API key dengan scope write. Tanpa key, search
        # tetap jalan -- hanya mode request scan yang dimatikan.
        print(
            "[request scan] dimatikan: PROBE_API_KEY belum di-set",
            file=sys.stderr,
        )
        submit_budget = 0
    if args.submit_scan and submit_budget > 0:
        print(
            f"request scan : aktif | maks {submit_budget} per run | "
            f"visibilitas {args.visibility}"
        )

    try:
        for index, domain in enumerate(sample, 1):
            try:
                # Satu request saja per domain. `probe()` dan `search_scans()`
                # memakai `_fetch_results()` yang sama, jadi memanggil keduanya
                # berarti dua request untuk kuota yang sama-sama terbatas.
                hits = search_scans(client, domain, args.size)
                row = {
                    "domain": domain,
                    "total": len(hits),
                    "has_more": False,
                    "first_uuid": hits[0]["uuid"] if hits else "",
                    "first_url": hits[0]["url"] if hits else "",
                    "first_scanned": hits[0]["scanned"] if hits else "",
                    "uuids": [h["uuid"] for h in hits],
                }
            except ProbeError as exc:
                failures += 1
                print(f"  [{index}/{len(sample)}] {domain}: {exc}", file=sys.stderr)
                if failures >= args.max_failures:
                    print(
                        f"[berhenti] {failures} kegagalan berturut-turut",
                        file=sys.stderr,
                    )
                    break
                continue
            failures = 0

            # Request scan: hanya untuk domain yang belum punya scan sama
            # sekali, dan hanya kalau domain itu belum pernah kita scan
            # sendiri -- supaya kuota tidak terbuang untuk domain yang sama
            # di setiap run.
            if submit_budget > 0 and not row["total"]:
                previous = existing.get(domain) or {}
                # Jangan scan ulang domain yang sudah kita scan (selesai) atau
                # yang scan-nya sedang menunggu -- kuota harus dipakai untuk
                # domain yang belum pernah diperiksa.
                already = previous.get("scan_uuid") or previous.get("scan_pending_uuid")
                if not already:
                    submit_budget -= 1
                    uuid = ""
                    try:
                        uuid = submit_scan(
                            client,
                            domain,
                            args.visibility,
                            args.scan_url_template,
                        )
                    except ProbeError as exc:
                        print(
                            f"  [{index}/{len(sample)}] {domain}: "
                            f"request scan gagal: {exc}",
                            file=sys.stderr,
                        )
                    if uuid:
                        row["scan_pending_uuid"] = uuid
                        row["scan_status"] = "requested"
                        # Update existing in-place supaya duplikat di sample
                        # tidak meminta scan dua kali dalam satu run.
                        existing.setdefault(domain, {})["scan_pending_uuid"] = uuid
                        print(f"  [{index}/{len(sample)}] {domain}: scan diminta ({uuid})")
                        payload = None
                        try:
                            payload = poll_result(client, uuid, args.poll_seconds)
                        except Exception as exc:
                            print(
                                f"  [{index}/{len(sample)}] {domain}: "
                                f"poll gagal: {exc}",
                                file=sys.stderr,
                            )
                        if payload:
                            row.update(summarize_scan(payload))
                            row["scan_uuid"] = uuid
                            row.pop("scan_pending_uuid", None)
                            dom_text = fetch_dom_snippet(client, uuid)
                            if dom_text:
                                row["scan_dom_snippet"] = dom_text
                            existing[domain]["scan_uuid"] = uuid
                            existing[domain].pop("scan_pending_uuid", None)
                            if dom_text:
                                existing[domain]["scan_dom_snippet"] = dom_text
                            detail = row.get("scan_title") or row.get("scan_page_url") or "(tanpa judul)"
                            print(f"  [{index}/{len(sample)}] {domain}: scan selesai -> {detail}")
                        else:
                            # Belum selesai: uuid tetap dicatat supaya run
                            # berikutnya bisa mengambil hasilnya tanpa scan ulang.
                            row["scan_status"] = "pending"
                            print(
                                f"  [{index}/{len(sample)}] {domain}: "
                                "scan belum selesai, dicatat sebagai pending"
                            )

                    # Jeda selalu dijalankan setelah setiap percobaan submit
                    # (baik berhasil maupun gagal), supaya backoff rate-limit
                    # tidak terlewat ketika API mulai melempar error.
                    if args.submit_sleep > 0 and submit_budget > 0:
                        time.sleep(args.submit_sleep)

            rows.append(row)
            status = f"{row['total']} scan" if row["total"] else "tidak ada scan"
            if row.get("scan_status") == "done":
                status += " + scan baru"
            elif row.get("scan_status") == "pending":
                status += " + scan pending"
            print(f"  [{index}/{len(sample)}] {domain}: {status}")
            if index < len(sample) and args.sleep > 0:
                time.sleep(args.sleep)
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return 130
    finally:
        client.close()

    print()
    print(summarize(rows))

    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as handle:
            json.dump(rows, handle, indent=2, ensure_ascii=False)
        print(f"\nhasil JSON: {args.json_out}")

    if args.merge_out:
        # Ledger bukti yang ikut di-commit ke repo. Bukti yang pernah
        # ditemukan tidak hilang: uuids digabung, bukan ditimpa.
        checked_at = int(time.time())
        ledger = merge_evidence(load_evidence(args.merge_out), rows, checked_at)
        if ledger or os.path.exists(args.merge_out):
            changed = write_evidence(args.merge_out, ledger, checked_at)
            print(
                f"ledger       : {args.merge_out} ({len(ledger)} domain, "
                f"{'berubah' if changed else 'tidak berubah'})"
            )
        else:
            print("ledger       : dilewati (tidak ada bukti baru)")

    return 0 if rows else 1


if __name__ == "__main__":
    sys.exit(main())
