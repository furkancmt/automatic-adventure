"""YouTube Yükleyici: kendi bilgisayarında çalışan masaüstü uygulaması.

Çalıştırmak için yukle.bat dosyasına çift tıkla
(ya da PowerShell'de: python youtube_yukleyici.py).

Gerekenler:
  - client_secret.json bu dosyanın yanında durmalı (Google Cloud'dan indirdiğin dosya)
  - pip install google-api-python-client google-auth-oauthlib
İstersen logo.png adlı bir resmi (yaklaşık 64 piksel) bu dosyanın yanına koy,
üst şeritte logo olarak görünür.
"""
import csv
import html
import io
import json
import os
import queue
import re
import threading
import time
import traceback
import webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    HAVE_GOOGLE = True
except ImportError:
    HAVE_GOOGLE = False

    class HttpError(Exception):
        pass

HERE = Path(__file__).resolve().parent
SETTINGS_FILE = HERE / "ayarlar.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.readonly"]
EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
COLUMNS = ["dosya", "baslik", "aciklama", "hashtagler", "etiketler",
           "gizlilik", "yayin_tarihi", "kapak", "cocuklara_yonelik",
           "platformlar", "tiktok_metin", "instagram_metin", "yt_link"]
LABEL_TO_API = {"özel": "private", "liste dışı": "unlisted", "herkese açık": "public"}
API_TO_LABEL = {v: k for k, v in LABEL_TO_API.items()}
ASCII_LABELS = {"ozel": "özel", "liste disi": "liste dışı", "herkese acik": "herkese açık"}
PRIVACY_HELP = {
    "özel": "Özel: videoyu sadece sen görürsün.",
    "liste dışı": "Liste dışı: bağlantıyı bilen herkes izler, aramada çıkmaz.",
    "herkese açık": "Herkese açık: herkes görür ve arama sonuçlarında çıkar.",
}
DAY_NAMES = ["Pzt", "Sal", "Çar", "Per", "Cum", "Cmt", "Paz"]
CATEGORY_ID = "22"
LANGUAGE = "tr"

# Renkler ve yazı tipleri
BG = "#F3F5F9"
CARD = "#FFFFFF"
NAVY = "#1B2440"
NAVY_SOFT = "#AEB8D4"
RED = "#E5322D"
RED_DARK = "#C4241F"
GREEN = "#1E9E5A"
BLUE = "#2F6FED"
TEXT = "#1F2430"
MUTED = "#6B7385"
BORDER = "#DDE2EC"
FONT = ("Segoe UI", 10)
FONT_B = ("Segoe UI", 10, "bold")
FONT_S = ("Segoe UI", 9)
FONT_H = ("Segoe UI", 12, "bold")


# ------------------------- Ayarlar ve tablo -------------------------

def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
    except OSError:
        pass


def read_rows(csv_path):
    if not csv_path.exists():
        return []
    raw = csv_path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1254")
    first_line = text.split("\n", 1)[0]
    delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","
    return list(csv.DictReader(io.StringIO(text), delimiter=delimiter))


def write_rows(csv_path, rows):
    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS, delimiter=";",
                                extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({c: (row.get(c) or "") for c in COLUMNS})


# ------------------------- Yardımcı işlevler -------------------------

def privacy_label(text):
    t = (text or "").strip().lower()
    if t in LABEL_TO_API:
        return t
    if t in API_TO_LABEL:
        return API_TO_LABEL[t]
    return ASCII_LABELS.get(t, "özel")


def yes(text, default=False):
    t = (text or "").strip().lower()
    if not t:
        return default
    return t in ("evet", "e", "yes", "y", "true", "1")


def format_hashtags(text):
    """'çocuk, hikaye #eğitim' -> '#çocuk #hikaye #eğitim' (en fazla 15 tane)."""
    seen, tags = set(), []
    for part in re.split(r"[,\s]+", (text or "").strip()):
        part = part.lstrip("#").strip()
        if part and part.lower() not in seen:
            seen.add(part.lower())
            tags.append("#" + part)
    return " ".join(tags[:15])


def publish_at(text):
    """'2026-12-10 18:00' (bilgisayarın saati) -> YouTube'un istediği UTC biçimi."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        dt = datetime.strptime(text, "%Y-%m-%d %H:%M")
    except ValueError:
        raise ValueError("Yayın tarihi '2026-12-10 18:00' biçiminde olmalı")
    if dt <= datetime.now() + timedelta(minutes=2):
        raise ValueError("Yayın tarihi geçmişte kalmış")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_schedule(start_day, time_text, weekdays, count):
    """Başlangıç gününden itibaren seçilen hafta günlerine saat dağıtır."""
    try:
        hour, minute = [int(x) for x in time_text.strip().split(":")]
        datetime(2000, 1, 1, hour, minute)
    except ValueError:
        raise ValueError("Saat '18:00' biçiminde olmalı")
    if not weekdays:
        raise ValueError("En az bir gün seç")
    out, day = [], start_day
    while len(out) < count:
        if day.weekday() in weekdays:
            out.append(datetime(day.year, day.month, day.day, hour, minute)
                       .strftime("%Y-%m-%d %H:%M"))
        day += timedelta(days=1)
    return out


def build_body(path, row):
    title = (row.get("baslik") or "").strip()
    if not title:
        title = path.stem.replace("_", " ").replace("-", " ").strip()
    description = (row.get("aciklama") or "").strip()
    hashtags = format_hashtags(row.get("hashtagler"))
    if hashtags:
        description = (description + "\n\n" + hashtags).strip()
    tags = [t.strip() for t in (row.get("etiketler") or "").split(",") if t.strip()]
    status = {"privacyStatus": LABEL_TO_API[privacy_label(row.get("gizlilik"))],
              "selfDeclaredMadeForKids": yes(row.get("cocuklara_yonelik"))}
    schedule = publish_at(row.get("yayin_tarihi"))
    if schedule:
        status["privacyStatus"] = "private"
        status["publishAt"] = schedule
    body = {"snippet": {"title": title[:100], "description": description,
                        "tags": tags, "categoryId": CATEGORY_ID,
                        "defaultLanguage": LANGUAGE},
            "status": status}
    return body, schedule


def status_tag(text):
    if text.startswith("Yükleniyor"):
        return "work"
    if text.startswith(("Yüklendi", "YouTube'da", "Tamamlandı")):
        return "ok"
    if text.startswith(("Hata", "Kanal", "Günlük", "Atlandı", "Durduruldu")):
        return "bad"
    return "ready"


# ------------------------- YouTube işlemleri -------------------------

PLATFORMS = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram"}
LIMITS = {"tiktok": 2200, "instagram": 2200}  # yaklaşık, güvenli tarafta tutulan sınırlar
STEPS = {
    "youtube": "Program yükler. Elle yüklemek istersen YouTube Studio'da \"Video yükle\" de, aşağıdakileri yapıştır.",
    "tiktok": "TikTok uygulamasında + düğmesine bas, videoyu seç, aşağıdaki metni açıklama kutusuna yapıştır.",
    "instagram": "Instagram'da + düğmesine, sonra Reel'e bas, videoyu seç, aşağıdaki metni açıklama kutusuna yapıştır.",
}


def platform_list(text):
    """'youtube, tiktok' -> ['youtube', 'tiktok'] (boşsa sadece youtube)."""
    keys = [t.strip().lower() for t in re.split(r"[,;\s]+", text or "") if t.strip()]
    keys = [k for k in dict.fromkeys(keys) if k in PLATFORMS]
    return keys or ["youtube"]


def default_title(row):
    title = (row.get("baslik") or "").strip()
    return title or Path(row.get("dosya") or "").stem.replace("_", " ").replace("-", " ").strip()


def platform_texts(row):
    """Her platform için hazır metin parçaları: {platform: [(etiket, metin), ...]}."""
    title = default_title(row)
    desc = (row.get("aciklama") or "").strip()
    tags = format_hashtags(row.get("hashtagler"))
    yt_desc = (desc + "\n\n" + tags).strip()
    tiktok = (row.get("tiktok_metin") or "").strip() or "\n\n".join(x for x in (title, tags) if x)
    insta = (row.get("instagram_metin") or "").strip() or "\n\n".join(x for x in (title, desc, tags) if x)
    return {"youtube": [("Başlık", title[:100]), ("Açıklama", yt_desc),
                        ("Etiketler", (row.get("etiketler") or "").strip())],
            "tiktok": [("Metin", tiktok)],
            "instagram": [("Metin", insta)]}


PACKAGE_TEMPLATE = """<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Paylaşım paketi</title>
<style>
body{margin:0;font:16px system-ui,sans-serif;background:#F3F5F9;color:#1F2430}
header{background:#1B2440;color:#fff;padding:14px 18px;border-bottom:4px solid #E5322D}
header b{font-size:20px}header small{display:block;color:#AEB8D4}
main{max-width:760px;margin:auto;padding:12px}
.card{background:#fff;border:1px solid #DDE2EC;border-radius:12px;padding:14px;margin-bottom:14px}
h2{margin:0 0 4px;color:#1B2440;font-size:19px}h3{margin:0 0 4px}.meta{color:#6B7385;font-size:14px;margin-bottom:8px}
.pl{border-left:5px solid #ccc;padding:6px 0 6px 12px;margin-top:14px}.pl p{margin:2px 0 8px;color:#6B7385;font-size:14px}
.youtube{border-color:#E5322D}.tiktok{border-color:#25A6B8}.instagram{border-color:#B83FA0}
.fh{display:flex;align-items:center;gap:10px}.fh b{flex:1}.c{color:#6B7385;font-size:13px}.bad{color:#C4241F;font-size:13px;font-weight:600}
button{font:inherit;font-weight:600;border:0;border-radius:8px;padding:8px 12px;background:#E5322D;color:#fff}
pre{white-space:pre-wrap;word-break:break-word;background:#F3F5F9;border-radius:8px;padding:10px;margin:6px 0 10px;font:inherit}
.dl{display:inline-block;margin:4px 0;padding:8px 12px;background:#E6EBF7;color:#1B2440;border-radius:8px;text-decoration:none;font-weight:600}
</style></head><body>
<header><b>▶ Paylaşım paketi</b><small>Her platform için hazır metinler. Kopyala, uygulamaya yapıştır.</small></header>
<main>__KARTLAR__</main>
<script>
function eski(t,ok){var a=document.createElement("textarea");a.value=t;document.body.appendChild(a);a.select();
 try{document.execCommand("copy");ok()}catch(e){alert("Kopyalanamadı, metni elle seç")}document.body.removeChild(a)}
function kopyala(b){var t=document.getElementById(b.dataset.t).innerText;
 var ok=function(){b.textContent="Kopyalandı ✔";setTimeout(function(){b.textContent="Kopyala"},1500)};
 if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(ok,function(){eski(t,ok)})}else{eski(t,ok)}}
</script></body></html>"""


def build_package_html(rows, link_fn=None):
    """Seçili platformlar için kopyala düğmeli, tek sayfalık paylaşım paketi üretir."""
    esc = html.escape
    cards, n = [], 0
    for row in rows:
        when = row.get("yayin_tarihi") or "Hemen"
        texts = platform_texts(row)
        head = ('<h2>' + esc(default_title(row)) + '</h2><div class="meta">Dosya: '
                + esc(row.get("dosya") or "") + ' · Planlanan zaman: ' + esc(when) + '</div>')
        if link_fn:
            head += '<a class="dl" href="' + esc(link_fn(row.get("dosya") or "")) + '">⬇ Videoyu indir</a>'
        blocks = []
        for key in platform_list(row.get("platformlar")):
            items = []
            for label, text in texts[key]:
                if not text:
                    continue
                n += 1
                limit = LIMITS.get(key)
                too_long = bool(limit) and len(text) > limit
                counter = str(len(text)) + " karakter" + (" · çok uzun" if too_long else "")
                items.append('<div class="fh"><b>' + label + '</b><span class="' + ("bad" if too_long else "c")
                             + '">' + counter + '</span><button onclick="kopyala(this)" data-t="t' + str(n)
                             + '">Kopyala</button></div><pre id="t' + str(n) + '">' + esc(text) + '</pre>')
            blocks.append('<div class="pl ' + key + '"><h3>' + PLATFORMS[key] + '</h3><p>' + esc(STEPS[key])
                          + '</p>' + "".join(items) + '</div>')
        cards.append('<section class="card">' + head + "".join(blocks) + '</section>')
    return PACKAGE_TEMPLATE.replace("__KARTLAR__", "".join(cards) or "<p>Hazırlanacak video yok.</p>")


GUIDE = {
    "Kurulum": [
        ("Başlamadan önce", [
            "Bu program Windows bilgisayarda çalışır ve videolarını senin YouTube kanalına yükler. Kurulum bir kez yapılır, yaklaşık 30-40 dakika sürebilir.",
            "Gerekenler:",
            "- Windows bilgisayar ve internet bağlantısı",
            "- Bir Google hesabı ve bu hesaba bağlı bir YouTube kanalı",
            "- youtube_yukleyici.py ve yukle.bat dosyaları (telefon için ayrıca mobil_sunucu.py ve mobil.bat)"]),
        ("1. Python'u kur", [
            "Windows'ta PowerShell'i aç ve şunu yaz:",
            "    python --version",
            "Bir sürüm numarası çıkıyorsa Python kurulu, 2. adıma geç. Çıkmıyorsa şunu çalıştır, bitince PowerShell'i kapatıp yeniden aç:",
            "    winget install --id Python.Python.3.12 -e"]),
        ("2. Kütüphaneleri kur", [
            "PowerShell'de şunu çalıştır:",
            "    pip install --retries 10 --timeout 60 google-api-python-client google-auth-oauthlib",
            "Successfully installed yazısını görünce tamam. Zaman aşımı hatası olursa komutu tekrar dene ya da telefonun hotspotuna bağlanıp dene."]),
        ("3. Google Cloud ayarı (bir kerelik)", [
            "Programın senin adına YouTube'a video yükleyebilmesi için Google'dan bir izin dosyası almalısın. Google'ın ekranları zaman zaman değişir, menü adları biraz farklı olabilir.",
            "- console.cloud.google.com adresine git ve YouTube kanalının bağlı olduğu Google hesabıyla giriş yap.",
            "- Üstteki proje seçiciden yeni bir proje oluştur (adı önemli değil).",
            "- 'API'ler ve Hizmetler' > 'Kitaplık' bölümünde 'YouTube Data API v3'ü bul ve 'Etkinleştir'e bas.",
            "- 'Google Auth Platform' (eski adıyla 'OAuth izin ekranı') bölümünü aç. Kullanıcı türü olarak 'Harici'yi seç, uygulama adı ve e-posta alanlarını doldur.",
            "- Aynı yerde 'Kitle' sekmesindeki 'Test kullanıcıları' bölümüne YouTube kanalının Gmail adresini ekle. Bunu atlarsan giriş sırasında 'erişim engellendi' hatası alırsın.",
            "- 'Veri erişimi' bölümünde gerekirse şu iki kapsamı ekle: youtube.upload ve youtube.readonly.",
            "- 'İstemciler' sayfasında 'İstemci oluştur' de, uygulama türü olarak 'Masaüstü uygulaması'nı seç ve oluştur.",
            "- Açılan pencerede 'JSON'u indir'e bas. İnen dosyanın adını client_secret.json yap (dikkat: sonu client_secret.json.json olmasın) ve youtube_yukleyici.py dosyasının yanına koy."]),
        ("4. İlk çalıştırma", [
            "- yukle.bat dosyasına çift tıkla. Hiçbir şey açılmazsa PowerShell'de 'python youtube_yukleyici.py' yazıp hatayı oradan oku.",
            "- Açılan pencerede 'Klasör seç' ile videolarının olduğu klasörü seç.",
            "- İlk yüklemede (ya da ilk istatistik güncellemesinde) tarayıcı açılır. Test kullanıcısı olarak eklediğin hesabı seç. 'Google bu uygulamayı doğrulamadı' uyarısında 'Gelişmiş' ve ardından devam seçeneğine tıkla, izinleri ver.",
            "- Bu giriş token.json dosyasına kaydedilir, sonraki seferlerde tekrar sorulmaz."]),
        ("5. Telefondan kullanmak istersen", [
            "- mobil.bat dosyasına çift tıkla. Siyah pencerede bir adres ve 6 haneli bir PIN yazar.",
            "- Windows güvenlik duvarı sorarsa 'Özel ağlar'a izin ver.",
            "- Telefon ve bilgisayar aynı Wi-Fi'da olsun. Telefonun tarayıcısında o adresi aç ve PIN'i gir.",
            "- Bilgisayar açık ve siyah pencere açık kalmalı. Sadece ev ağında çalışır."]),
    ],
    "Kullanım": [
        ("Ekranın dört adımı", [
            "- 1. Klasör: videolarının olduğu klasörü seç. Program içindeki videoları listeler. Sonradan eklediklerin için 'Yenile'ye bas.",
            "- 2. Videolar: soldaki listeden bir videoya tıkla.",
            "- 3. Bilgiler: sağdaki kutulara başlığını, açıklamasını ve diğer bilgileri yaz.",
            "- 4. Yükleme: 'Videoları yükle' düğmesine bas."]),
        ("Bilgi kutuları ne işe yarar?", [
            "- Başlık: videonun adı. Boş bırakırsan dosya adı kullanılır.",
            "- Açıklama: videonun altında görünen yazı.",
            "- Hashtagler: açıklamanın sonuna eklenir. Virgülle yaz: çocuk, hikaye. Kare işaretini program koyar.",
            "- Etiketler: videoda görünmez, YouTube'un videoyu bulmasına yardım eder.",
            "- Gizlilik: Özel (sadece sen görürsün), Liste dışı (bağlantıyı bilen izler), Herkese açık (herkes görür).",
            "- Yayın zamanı: boşsa video hemen yüklenir. Doluysa video özel yüklenir ve o saatte kendiliğinden yayınlanır. Örnek: 2026-12-14 18:00",
            "- Kapak resmi: isteğe bağlı. Kanalın doğrulanmamışsa YouTube bunu kabul etmeyebilir.",
            "- Çocuklara yönelik mi: YouTube bunu her video için bildirmeni ister."]),
        ("Otomatik takvim", [
            "'Otomatik takvim' düğmesiyle ilk yayın gününü, saati ve hangi günlerde yayınlanacağını seçersin. Program bekleyen videoları bu günlere sırayla dağıtır. Örnek: her Pazartesi, Çarşamba, Cuma saat 18:00."]),
        ("Ayarları hepsine uygula", [
            "Seçili videonun hashtag, etiket, gizlilik ve çocuklara yönelik ayarlarını bekleyen bütün videolara kopyalar. Başlık, açıklama ve yayın zamanı değişmez."]),
        ("Yükleme", [
            "- 'Videoları yükle': bekleyen videoları sırayla yükler. 'Tek seferde en fazla' kutusu bir seferde kaç video yükleneceğini sınırlar, çünkü YouTube günlük sınır koyar.",
            "- 'Sadece seçiliyi yükle': yalnızca listede seçili videoyu yükler.",
            "- 'Durdur': yüklemeyi durdurur.",
            "- Yüklenen videolar 'yuklenenler' klasörüne taşınır, bağlantıları yukleme_kaydi.csv dosyasında durur.",
            "- Ekranın altındaki 'Ne oluyor?' kutusu neyin yapıldığını ve hataları gösterir."]),
        ("TikTok ve Instagram", [
            "Bu program TikTok ve Instagram'a video yüklemez, ama o platformlar için metinleri hazırlar.",
            "- 'TikTok ve Instagram' sekmesinden videonun hangi platformlara gideceğini işaretle, istersen o platforma özel metin yaz.",
            "- 'Paylaşım paketi' düğmesi hazır metinleri tarayıcıda bir sayfada açar. Kopyala düğmesiyle metni alıp uygulamada yapıştırırsın.",
            "- YouTube'a yüklenen ama başka platform da işaretli olan videolar klasörde kalır. Her yerde paylaşınca 'Her yerde paylaşıldı, klasörden kaldır' düğmesine bas."]),
        ("Kanal istatistikleri", [
            "Üstteki şeritte takipçi, toplam izlenme ve video sayını görürsün. '↻ Güncelle' rakamları YouTube'dan çeker, 'Son videolar' son 10 videonun izlenme, beğeni ve yorum sayılarını gösterir. İlk güncellemede tarayıcıda ek bir izin istenir. YouTube takipçi sayısını yuvarlayarak verebilir, takipçi sayısı gizliyse 'Gizli' yazar."]),
        ("Telefondan kullanım", [
            "Telefon sayfasında aynı işleri yaparsın: bilgileri düzenle, takvim kur, yükle, istatistiklere bak, telefondan bilgisayara video ekle ve paylaşım paketini aç (videoyu telefona indirebilirsin)."]),
        ("Dosyalar", [
            "- videolar.csv: video bilgilerin. Excel'de açıp düzenleyebilirsin. Program kaydederken dosya Excel'de kapalı olmalı.",
            "- yukleme_kaydi.csv: yüklenen videoların bağlantıları.",
            "- client_secret.json ve token.json: Google izin dosyaları. Kimseyle paylaşma. token.json'u silersen bir sonraki işlemde yeniden giriş istenir.",
            "- ayarlar.json: seçtiğin klasör, telefon PIN'i ve son istatistikler."]),
    ],
    "Sorun giderme": [
        ("Hiçbir şey açılmıyor", [
            "PowerShell'de programın klasörüne girip şunu yaz, hatayı orada görürsün:",
            "    python youtube_yukleyici.py"]),
        ("'Eksik kütüphane' uyarısı", [
            "2. kurulum adımındaki pip komutunu çalıştır. Zaman aşımı olursa tekrar dene ya da telefon hotspotuna bağlan."]),
        ("Giriş sırasında 403 / erişim engellendi", [
            "Giriş yaptığın Gmail adresi Google Cloud'da 'Test kullanıcıları' listesinde olmayabilir. Google Auth Platform > Kitle bölümünden ekle ve giriş ekranında aynı hesabı seç. Yine olmazsa 'Veri erişimi' bölümüne youtube.upload ve youtube.readonly kapsamlarını ekle."]),
        ("Giriş izni bir hafta sonra bitti", [
            "Proje 'Test' modunda kaldığı sürece izin yaklaşık bir haftada bitebilir. token.json dosyasını sil ve işlemi tekrarla, giriş yeniden istenir."]),
        ("Kanal yükleme limiti doldu", [
            "YouTube kanalının yükleme sınırına takılmışsın. Kanalını telefon numarasıyla doğrula (youtube.com/verify) ve yaklaşık 24 saat bekle. Önce YouTube Studio'dan elle bir video yüklemeyi dene, orada da engel çıkıyorsa sorun kanaldadır."]),
        ("Günlük API kotası doldu", [
            "Google günlük bir kota koyar. Yarın tekrar dene ve 'Tek seferde en fazla' kutusunu küçük tut."]),
        ("Videolar özel yüklendi", [
            "Gizliliği özel ya da yayın zamanı seçtiysen bu beklenen bir durum. Benim bildiğim kadarıyla doğrulanmamış yeni Google projelerinden yüklenen videolar da özel kalabiliyor. Videoyu YouTube Studio'dan elle herkese açık yapabilirsin."]),
        ("Kapak resmi eklenemedi", [
            "YouTube, özel kapak resmini kanalın doğrulanmasını şart koşabiliyor. youtube.com/verify adresinden doğrula."]),
        ("Telefon bağlanamıyor", [
            "- Telefon ve bilgisayar aynı Wi-Fi'da mı?",
            "- mobil.bat'ın siyah penceresi açık mı?",
            "- Windows güvenlik duvarı sorusunda 'Özel ağlar'a izin verdin mi?",
            "- Adresi ve PIN'i siyah penceredeki gibi yazdın mı?"]),
        ("videolar.csv kaydedilemiyor", [
            "Dosya Excel'de açıksa program yazamaz. Excel'i kapat ve tekrar dene."]),
    ],
}

GUIDE_TEMPLATE = """<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Kılavuz</title>
<style>
body{margin:0;font:16px/1.5 system-ui,sans-serif;background:#F3F5F9;color:#1F2430}
header{background:#1B2440;color:#fff;padding:14px 18px;border-bottom:4px solid #E5322D}
header b{font-size:20px}header a{color:#AEB8D4;display:block;margin-top:4px}
main{max-width:760px;margin:auto;padding:12px 16px 40px;background:#fff;border:1px solid #DDE2EC;border-radius:12px;margin-top:12px}
nav a{display:inline-block;margin:8px 8px 0 0;padding:8px 12px;border-radius:8px;background:#E6EBF7;color:#1B2440;text-decoration:none;font-weight:600}
h1{color:#E5322D;border-bottom:2px solid #DDE2EC;padding-bottom:6px;margin-top:34px}h2{color:#1B2440;margin:22px 0 4px;font-size:18px}
pre{background:#EEF2FB;border-radius:8px;padding:10px;overflow-x:auto;margin:6px 0;color:#1B2440}p{margin:6px 0}ul{margin:6px 0;padding-left:22px}
</style></head><body>
<header><b>▶ YouTube Yükleyici: Kılavuz</b><a href="/">← Uygulamaya dön</a></header>
<main>__NAV__ __ICERIK__</main></body></html>"""


def build_guide_html():
    esc = html.escape
    nav = "".join('<a href="#t' + str(i) + '">' + esc(name) + '</a>' for i, name in enumerate(GUIDE))
    out = []
    for i, (tab, sections) in enumerate(GUIDE.items()):
        out.append('<h1 id="t' + str(i) + '">' + esc(tab) + '</h1>')
        for title, lines in sections:
            out.append('<h2>' + esc(title) + '</h2>')
            in_list = False
            for line in lines:
                kind = "code" if line.startswith("    ") else "li" if line.startswith("- ") else "p"
                if in_list and kind != "li":
                    out.append('</ul>')
                    in_list = False
                if kind == "li":
                    if not in_list:
                        out.append('<ul>')
                        in_list = True
                    out.append('<li>' + esc(line[2:]) + '</li>')
                elif kind == "code":
                    out.append('<pre>' + esc(line.strip()) + '</pre>')
                else:
                    out.append('<p>' + esc(line) + '</p>')
            if in_list:
                out.append('</ul>')
    return GUIDE_TEMPLATE.replace("__NAV__", "<nav>" + nav + "</nav>").replace("__ICERIK__", "".join(out))


def fill_guide_text(text, sections):
    """Kılavuz bölümlerini bir Text kutusuna başlık, madde ve komut biçimleriyle yazar."""
    text.tag_configure("h", font=("Segoe UI", 13, "bold"), foreground=NAVY, spacing1=14, spacing3=4)
    text.tag_configure("p", font=FONT, foreground=TEXT, spacing3=3)
    text.tag_configure("li", font=FONT, foreground=TEXT, lmargin1=18, lmargin2=34, spacing3=3)
    text.tag_configure("kod", font=("Consolas", 10), background="#EEF2FB", foreground=NAVY,
                       lmargin1=18, lmargin2=18, spacing1=2, spacing3=4)
    for title, lines in sections:
        text.insert("end", title + "\n", "h")
        for line in lines:
            if line.startswith("    "):
                text.insert("end", line.strip() + "\n", "kod")
            elif line.startswith("- "):
                text.insert("end", "•  " + line[2:] + "\n", "li")
            else:
                text.insert("end", line + "\n", "p")
    text.config(state="disabled")


def token_has_scopes(token_file):
    """token.json eski bir sürümden kaldıysa (izin eksikse) yeniden giriş istenir."""
    try:
        info = json.loads(token_file.read_text(encoding="utf-8"))
        return set(SCOPES) <= set(info.get("scopes") or [])
    except (OSError, ValueError):
        return False


def fmt_num(n):
    return "Gizli" if n is None else f"{n:,}".replace(",", ".")


def fetch_stats(service, recent=10):
    """Kanalın takipçi, toplam izlenme, video sayısı ve son videolarının istatistikleri."""
    resp = service.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        raise ValueError("Bu Google hesabında YouTube kanalı bulunamadı")
    item = items[0]
    stats = item.get("statistics", {})
    out = {"kanal": item["snippet"]["title"],
           "takipci": None if stats.get("hiddenSubscriberCount") else int(stats.get("subscriberCount", 0)),
           "izlenme": int(stats.get("viewCount", 0)),
           "video": int(stats.get("videoCount", 0)),
           "son": []}
    uploads = item["contentDetails"]["relatedPlaylists"]["uploads"]
    playlist = service.playlistItems().list(part="contentDetails", playlistId=uploads,
                                            maxResults=recent).execute()
    ids = [i["contentDetails"]["videoId"] for i in playlist.get("items", [])]
    if ids:
        videos = service.videos().list(part="snippet,statistics", id=",".join(ids)).execute()
        for v in videos.get("items", []):
            s = v.get("statistics", {})
            out["son"].append({"baslik": v["snippet"]["title"],
                               "tarih": v["snippet"]["publishedAt"][:10],
                               "izlenme": int(s.get("viewCount", 0)),
                               "begeni": int(s.get("likeCount", 0)),
                               "yorum": int(s.get("commentCount", 0))})
    return out


def get_service():
    token_file = HERE / "token.json"
    secret_file = HERE / "client_secret.json"
    creds = None
    if token_file.exists() and token_has_scopes(token_file):
        creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(secret_file), SCOPES)
            creds = flow.run_local_server(port=0)
        token_file.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)


def upload_video(service, path, body, on_progress, stop_event):
    media = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True)
    request = service.videos().insert(part="snippet,status", body=body,
                                      media_body=media)
    response, retries = None, 0
    while response is None:
        if stop_event.is_set():
            raise RuntimeError("Durduruldu")
        try:
            status, response = request.next_chunk()
            if status:
                on_progress(int(status.progress() * 100))
        except (HttpError, OSError) as err:
            if isinstance(err, HttpError) and err.resp.status < 500:
                raise
            retries += 1
            if retries > 8:
                raise
            time.sleep(min(2 ** retries, 60))
    return response["id"]


def set_thumbnail(service, video_id, thumb_path):
    service.thumbnails().set(videoId=video_id,
                             media_body=MediaFileUpload(str(thumb_path))).execute()


# ------------------------- Arayüz parçaları -------------------------

BUTTON_KINDS = {
    "primary": (RED, RED_DARK, "white"),
    "soft": ("#E6EBF7", "#D5DDF0", NAVY),
    "ghost": ("#FFFFFF", "#EEF1F8", NAVY),
    "danger": ("#FDE8E7", "#FAD3D1", RED_DARK),
    "header": ("#2B3558", "#37437A", "white"),
}


def make_button(parent, text, command, kind="soft", big=False):
    bg, hover, fg = BUTTON_KINDS[kind]
    button = tk.Button(
        parent, text=text, command=command, bg=bg, fg=fg, activebackground=hover,
        activeforeground=fg, relief="flat", bd=0, cursor="hand2",
        padx=22 if big else 14, pady=10 if big else 7, highlightthickness=0,
        font=("Segoe UI", 11, "bold") if big else FONT_B, disabledforeground="#A8AEBD")
    button.bind("<Enter>", lambda _e: button.config(bg=hover) if str(button["state"]) == "normal" else None)
    button.bind("<Leave>", lambda _e: button.config(bg=bg))
    return button


def make_card(parent, title, subtitle=None):
    """Beyaz, ince çerçeveli kutu döndürür: (dış çerçeve, içerik alanı, başlık satırı)."""
    outer = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
    head = tk.Frame(outer, bg=CARD)
    head.pack(fill="x", padx=14, pady=(12, 0))
    tk.Label(head, text=title, bg=CARD, fg=NAVY, font=FONT_H).pack(side="left")
    if subtitle:
        tk.Label(outer, text=subtitle, bg=CARD, fg=MUTED, font=FONT_S,
                 anchor="w", justify="left", wraplength=480).pack(fill="x", padx=14)
    body = tk.Frame(outer, bg=CARD)
    body.pack(fill="both", expand=True, padx=14, pady=10)
    return outer, body, head


class Tip:
    """Fareyi üstüne getirince küçük açıklama balonu gösterir."""

    def __init__(self, widget, text):
        self.widget, self.text, self.win = widget, text, None
        widget.bind("<Enter>", self.show, add="+")
        widget.bind("<Leave>", self.hide, add="+")

    def show(self, _event=None):
        if self.win:
            return
        x = self.widget.winfo_rootx() + 8
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.win = tk.Toplevel(self.widget)
        self.win.wm_overrideredirect(True)
        self.win.wm_geometry(f"+{x}+{y}")
        tk.Label(self.win, text=self.text, bg="#2B3452", fg="white", padx=10, pady=6,
                 justify="left", wraplength=340, font=FONT_S).pack()

    def hide(self, _event=None):
        if self.win:
            self.win.destroy()
            self.win = None


def draw_logo(canvas, size=56):
    """Kırmızı oynat düğmeli, yukarı oklu basit bir logo çizer."""
    s = size
    pts = [8, 12, s - 8, 12, s - 4, 16, s - 4, s - 20, s - 8, s - 16,
           8, s - 16, 4, s - 20, 4, 16]
    canvas.create_polygon(pts, smooth=True, fill=RED, outline=RED)
    canvas.create_polygon(s * 0.40, 0.30 * s, s * 0.40, 0.62 * s, s * 0.66, 0.46 * s,
                          fill="white", outline="white")
    cx, cy, r = s - 12, s - 12, 11
    canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill="white", outline=NAVY, width=2)
    canvas.create_polygon(cx, cy - 6, cx - 6, cy + 1, cx - 2, cy + 1, cx - 2, cy + 6,
                          cx + 2, cy + 6, cx + 2, cy + 1, cx + 6, cy + 1,
                          fill=RED, outline=RED)


HELP_TEXT = (
    "Bu program videolarını YouTube'a senin yerine yükler.\n\n"
    "1. Videoların olduğu klasörü seç.\n"
    "2. Soldaki listeden bir video seç, sağdaki kutuları doldur (başlık, açıklama gibi).\n"
    "3. İstersen \"Otomatik takvim\" ile videoların hangi günlerde yayınlanacağını ayarla.\n"
    "4. \"Videoları yükle\" düğmesine bas. İlk seferde tarayıcı açılıp Google hesabınla "
    "izin isteyecek, izin ver.\n\n"
    "Gizlilik:\n"
    "  Özel: sadece sen görürsün.\n"
    "  Liste dışı: bağlantıyı bilen izler.\n"
    "  Herkese açık: herkes görür.\n\n"
    "Yayın zamanı doluysa video özel yüklenir ve o saatte kendiliğinden yayınlanır.\n\n"
    "TikTok ve Instagram: \"TikTok ve Instagram\" sekmesinden platformları işaretle, sonra alttaki "
    "\"Paylaşım paketi\" düğmesine bas. Hazır metinleri kopyalayıp videoyu o uygulamalardan paylaşırsın.\n\n"
    "Yüklenen videolar \"yuklenenler\" klasörüne taşınır. Bağlantıları "
    "yukleme_kaydi.csv dosyasında durur.")


# ------------------------- Pencere -------------------------

class App:
    def __init__(self, root):
        self.root = root
        root.title("YouTube Yükleyici")
        root.geometry("1220x860")
        root.minsize(1180, 780)
        root.configure(bg=BG)
        self.settings = load_settings()
        folder = self.settings.get("klasor")
        self.folder = Path(folder) if folder else None
        self.rows = []
        self.current = None
        self.msgs = queue.Queue()
        self.stop_event = threading.Event()
        self.busy = False
        self.stats_busy = False
        self.logo_image = None
        self.setup_styles()
        self.build_ui()
        if self.settings.get("stats"):
            self.show_stats(self.settings["stats"], self.settings.get("stats_zamani"))
        if not HAVE_GOOGLE:
            messagebox.showwarning(
                "Eksik kütüphane",
                "Google kütüphaneleri kurulu değil. PowerShell'de şunu çalıştır:\n\n"
                "pip install google-api-python-client google-auth-oauthlib")
        if self.folder and self.folder.exists():
            self.load_folder()
        else:
            root.after(300, self.choose_folder)
        root.after(150, self.poll)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ----- görünüm -----
    def setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background=CARD, fieldbackground=CARD,
                        foreground=TEXT, rowheight=32, borderwidth=0, font=FONT)
        style.configure("Treeview.Heading", background="#E8ECF5", foreground=NAVY,
                        font=FONT_B, relief="flat", padding=6)
        style.map("Treeview", background=[("selected", "#DCE6FF")],
                  foreground=[("selected", NAVY)])
        style.configure("TEntry", padding=6, fieldbackground="white")
        style.configure("TCombobox", padding=5, fieldbackground="white")
        style.configure("TSpinbox", padding=4, fieldbackground="white")
        style.configure("Red.Horizontal.TProgressbar", troughcolor="#E6EBF7",
                        background=RED, thickness=10, borderwidth=0)

    def build_ui(self):
        self.build_header()
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=16, pady=(12, 12))
        self.build_folder_bar(body)
        mid = tk.Frame(body, bg=BG)
        mid.pack(fill="both", expand=True, pady=10)
        mid.columnconfigure(0, weight=2, uniform="m")
        mid.columnconfigure(1, weight=3, uniform="m")
        mid.rowconfigure(0, weight=1)
        self.build_list_card(mid)
        self.build_form_card(mid)
        self.build_action_bar(body)
        self.build_log(body)

    def build_header(self):
        header = tk.Frame(self.root, bg=NAVY)
        header.pack(fill="x")
        inner = tk.Frame(header, bg=NAVY)
        inner.pack(fill="x", padx=18, pady=12)
        logo_file = HERE / "logo.png"
        placed = False
        if logo_file.exists():
            try:
                img = tk.PhotoImage(file=str(logo_file))
                factor = max(1, -(-img.height() // 64))
                self.logo_image = img.subsample(factor, factor) if factor > 1 else img
                tk.Label(inner, image=self.logo_image, bg=NAVY).pack(side="left")
                placed = True
            except tk.TclError:
                placed = False
        if not placed:
            canvas = tk.Canvas(inner, width=56, height=56, bg=NAVY, highlightthickness=0)
            draw_logo(canvas, 56)
            canvas.pack(side="left")
        titles = tk.Frame(inner, bg=NAVY)
        titles.pack(side="left", padx=14)
        tk.Label(titles, text="YouTube Yükleyici", bg=NAVY, fg="white",
                 font=("Segoe UI", 20, "bold")).pack(anchor="w")
        tk.Label(titles, text="Videolarını hazırla, zamanla ve tek tıkla YouTube'a yükle",
                 bg=NAVY, fg=NAVY_SOFT, font=FONT).pack(anchor="w")
        make_button(inner, "Kılavuz", self.show_guide, "header").pack(side="right")
        self.btn_recent = make_button(inner, "Son videolar", self.show_recent, "header")
        self.btn_recent.pack(side="right", padx=6)
        self.btn_stats = make_button(inner, "↻ Güncelle", self.refresh_stats, "header")
        self.btn_stats.pack(side="right")
        self.stats_tip = Tip(self.btn_stats, "Kanal istatistiklerini YouTube'dan çeker. Henüz güncellenmedi.")
        tiles = tk.Frame(inner, bg=NAVY)
        tiles.pack(side="right", padx=18)
        self.stat_labels = {}
        for key, caption in (("takipci", "Takipçi"), ("izlenme", "Toplam izlenme"), ("video", "Video")):
            box = tk.Frame(tiles, bg="#2B3558", padx=14, pady=6)
            box.pack(side="left", padx=4)
            num = tk.Label(box, text="—", bg="#2B3558", fg="white", font=("Segoe UI", 16, "bold"))
            num.pack()
            tk.Label(box, text=caption, bg="#2B3558", fg=NAVY_SOFT, font=FONT_S).pack()
            self.stat_labels[key] = num
        tk.Frame(header, bg=RED, height=4).pack(fill="x")

    def build_folder_bar(self, parent):
        outer, body, _ = make_card(parent, "1.  Videoların klasörü")
        outer.pack(fill="x")
        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x")
        self.lbl_folder = tk.Label(row, text="Henüz klasör seçilmedi", bg=CARD, fg=TEXT,
                                   font=FONT_B, anchor="w")
        self.lbl_folder.pack(side="left", fill="x", expand=True)
        folder_btn = make_button(row, "Klasör seç", self.choose_folder, "primary")
        folder_btn.pack(side="right")
        Tip(folder_btn, "Videolarının bulunduğu klasörü seç. Program içindeki videoları listeler.")
        refresh = make_button(row, "Yenile", self.reload, "soft")
        refresh.pack(side="right", padx=6)
        Tip(refresh, "Klasöre sonradan eklediğin videoları listeye getirir.")
        open_btn = make_button(row, "Klasörü aç", self.open_folder, "soft")
        open_btn.pack(side="right")

    def build_list_card(self, parent):
        outer, body, head = make_card(parent, "2.  Videolar", "Düzenlemek için birine tıkla.")
        outer.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        self.lbl_summary = tk.Label(head, text="", bg=CARD, fg=MUTED, font=FONT_S)
        self.lbl_summary.pack(side="right")
        holder = tk.Frame(body, bg=CARD)
        holder.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(holder, columns=("video", "yayin", "durum"),
                                 show="headings", selectmode="browse")
        for col, text, width in (("video", "Video", 190), ("yayin", "Yayın zamanı", 120),
                                 ("durum", "Durum", 140)):
            self.tree.heading(col, text=text)
            self.tree.column(col, width=width, anchor="w")
        self.tree.tag_configure("ready", foreground=TEXT)
        self.tree.tag_configure("work", foreground=BLUE)
        self.tree.tag_configure("ok", foreground=GREEN)
        self.tree.tag_configure("bad", foreground=RED_DARK)
        scroll = ttk.Scrollbar(holder, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.lbl_empty = tk.Label(
            holder, text="Bu klasörde video yok.\n\nYukarıdan \"Klasör seç\" düğmesiyle\nvideoların olduğu klasörü seç.",
            bg=CARD, fg=MUTED, font=FONT, justify="center")

    def build_form_card(self, parent):
        outer, card_body, _ = make_card(parent, "3.  Seçili videonun bilgileri")
        outer.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        notebook = ttk.Notebook(card_body)
        notebook.pack(fill="both", expand=True)
        body = tk.Frame(notebook, bg=CARD, padx=4, pady=6)
        other = tk.Frame(notebook, bg=CARD, padx=4, pady=6)
        notebook.add(body, text="  Genel ve YouTube  ")
        notebook.add(other, text="  TikTok ve Instagram  ")
        body.columnconfigure(1, weight=1)
        other.columnconfigure(0, weight=1)
        self.build_other_tab(other)
        self.v_baslik = tk.StringVar()
        self.v_hashtag = tk.StringVar()
        self.v_etiket = tk.StringVar()
        self.v_gizlilik = tk.StringVar(value="özel")
        self.v_tarih = tk.StringVar()
        self.v_kapak = tk.StringVar()
        self.v_kids = tk.StringVar(value="hayır")
        self.v_gizlilik.trace_add("write", self.update_privacy_hint)

        self.lbl_file = tk.Label(body, text="Dosya: -", bg="#EEF2FB", fg=NAVY, font=FONT_B,
                                 anchor="w", padx=10, pady=6)
        self.lbl_file.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))

        def field(r, name, hint):
            tk.Label(body, text=name, bg=CARD, fg=NAVY, font=FONT_B, anchor="nw").grid(
                row=r, column=0, sticky="nw", padx=(0, 10), pady=(6, 0))
            if hint:
                tk.Label(body, text=hint, bg=CARD, fg=MUTED, font=FONT_S, anchor="w",
                         justify="left", wraplength=360).grid(row=r + 1, column=1, columnspan=2,
                                                              sticky="w", pady=(0, 2))

        field(1, "Başlık", "Videonun adı. Boş bırakırsan dosya adı kullanılır.")
        ttk.Entry(body, textvariable=self.v_baslik).grid(row=1, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        field(3, "Açıklama", "Videonun altında görünen yazı.")
        self.t_aciklama = tk.Text(body, height=4, wrap="word", font=FONT, relief="solid",
                                  bd=1, highlightthickness=0, padx=6, pady=4)
        self.t_aciklama.grid(row=3, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        field(5, "Hashtagler", "Açıklamanın sonuna eklenir. Virgülle yaz. Örnek: çocuk, hikaye, eğitim")
        ttk.Entry(body, textvariable=self.v_hashtag).grid(row=5, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        field(7, "Etiketler", "Videoda görünmez, YouTube'un videoyu bulmasına yardım eder. Virgülle yaz.")
        ttk.Entry(body, textvariable=self.v_etiket).grid(row=7, column=1, columnspan=2, sticky="ew", pady=(6, 0))
        field(9, "Gizlilik", "")
        ttk.Combobox(body, textvariable=self.v_gizlilik, state="readonly", width=16,
                     values=list(LABEL_TO_API)).grid(row=9, column=1, sticky="w", pady=(6, 0))
        self.lbl_privacy = tk.Label(body, text=PRIVACY_HELP["özel"], bg=CARD, fg=MUTED,
                                    font=FONT_S, anchor="w", justify="left", wraplength=360)
        self.lbl_privacy.grid(row=10, column=1, columnspan=2, sticky="w")
        field(11, "Yayın zamanı", "Boşsa video hemen yüklenir. Doluysa o saatte yayınlanır. Örnek: 2026-12-10 18:00")
        ttk.Entry(body, textvariable=self.v_tarih, width=22).grid(row=11, column=1, sticky="w", pady=(6, 0))
        field(13, "Kapak resmi", "İsteğe bağlı. YouTube kanalın doğrulanmışsa kullanılır.")
        ttk.Entry(body, textvariable=self.v_kapak).grid(row=13, column=1, sticky="ew", pady=(6, 0))
        make_button(body, "Gözat", self.pick_cover, "soft").grid(row=13, column=2, padx=(8, 0), pady=(6, 0))
        field(15, "Çocuklara yönelik mi?", "YouTube bunu her video için bildirmeni ister.")
        ttk.Combobox(body, textvariable=self.v_kids, state="readonly", width=8,
                     values=["hayır", "evet"]).grid(row=15, column=1, sticky="w", pady=(6, 0))

    def build_other_tab(self, tab):
        tk.Label(tab, text="Bu video hangi platformlara paylaşılacak?", bg=CARD, fg=NAVY,
                 font=FONT_B).grid(row=0, column=0, sticky="w")
        checks = tk.Frame(tab, bg=CARD)
        checks.grid(row=1, column=0, sticky="w", pady=(2, 0))
        self.plat_vars = {}
        for key, name in PLATFORMS.items():
            var = tk.IntVar(value=1 if key == "youtube" else 0)
            tk.Checkbutton(checks, text=name, variable=var, bg=CARD, font=FONT,
                           activebackground=CARD).pack(side="left", padx=(0, 14))
            self.plat_vars[key] = var
        tk.Label(tab, text="YouTube'a program kendisi yükler. TikTok ve Instagram için metinler hazırlanır, "
                           "videoyu o uygulamalardan sen paylaşırsın (alttaki \"Paylaşım paketi\" düğmesi).",
                 bg=CARD, fg=MUTED, font=FONT_S, justify="left", wraplength=400).grid(
            row=2, column=0, sticky="w", pady=(4, 8))
        for row_no, (name, attr) in enumerate((("TikTok metni", "t_tiktok"), ("Instagram metni", "t_insta"))):
            tk.Label(tab, text=name, bg=CARD, fg=NAVY, font=FONT_B).grid(row=3 + row_no * 3, column=0, sticky="w")
            tk.Label(tab, text="Boşsa başlık, açıklama ve hashtaglerden otomatik hazırlanır.", bg=CARD,
                     fg=MUTED, font=FONT_S).grid(row=4 + row_no * 3, column=0, sticky="w")
            box = tk.Text(tab, height=4, wrap="word", font=FONT, relief="solid", bd=1,
                          highlightthickness=0, padx=6, pady=4)
            box.grid(row=5 + row_no * 3, column=0, sticky="ew", pady=(2, 8))
            setattr(self, attr, box)
        make_button(tab, "Her yerde paylaşıldı, klasörden kaldır", self.archive_current, "soft").grid(
            row=9, column=0, sticky="w", pady=(4, 0))

    def build_action_bar(self, parent):
        outer, body, _ = make_card(parent, "4.  Yayın ve yükleme")
        outer.pack(fill="x")
        row = tk.Frame(body, bg=CARD)
        row.pack(fill="x")
        schedule = make_button(row, "Otomatik takvim…", self.schedule_dialog, "soft")
        schedule.pack(side="left")
        Tip(schedule, "Videoların hangi günlerde ve saatte yayınlanacağını tek seferde ayarlar. "
                      "Örnek: her Pazartesi, Çarşamba, Cuma saat 18:00.")
        apply_all = make_button(row, "Ayarları hepsine uygula", self.apply_to_all, "soft")
        apply_all.pack(side="left", padx=8)
        Tip(apply_all, "Seçili videonun hashtag, etiket, gizlilik ve çocuklara yönelik ayarlarını "
                       "bekleyen bütün videolara kopyalar.")
        package = make_button(row, "Paylaşım paketi", self.open_package, "soft")
        package.pack(side="left")
        Tip(package, "TikTok, Instagram ve YouTube için hazır açıklama ve hashtag metinlerini tek sayfada "
                     "açar. Kopyala düğmesiyle uygulamalara yapıştırırsın.")
        self.btn_upload = make_button(row, "▶  Videoları yükle", lambda: self.start_upload(False),
                                      "primary", big=True)
        self.btn_upload.pack(side="right")
        self.btn_stop = make_button(row, "Durdur", self.stop_event.set, "danger")
        self.btn_stop.pack(side="right", padx=8)
        self.btn_stop.config(state="disabled")
        self.btn_one = make_button(row, "Sadece seçiliyi yükle", lambda: self.start_upload(True), "ghost")
        self.btn_one.pack(side="right", padx=(0, 8))
        limit = tk.Frame(row, bg=CARD)
        limit.pack(side="right", padx=14)
        tk.Label(limit, text="Tek seferde en fazla", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        self.v_limit = tk.IntVar(value=5)
        ttk.Spinbox(limit, from_=1, to=50, width=4, textvariable=self.v_limit).pack(side="left", padx=4)
        tk.Label(limit, text="video", bg=CARD, fg=MUTED, font=FONT_S).pack(side="left")
        Tip(limit, "YouTube günlük yükleme sayısını sınırlıyor. Sınıra takılmamak için küçük tut.")
        self.progress = ttk.Progressbar(body, maximum=100, style="Red.Horizontal.TProgressbar")
        self.progress.pack(fill="x", pady=(10, 0))

    def build_log(self, parent):
        wrap = tk.Frame(parent, bg=BG)
        wrap.pack(fill="x", pady=(10, 0))
        tk.Label(wrap, text="Ne oluyor?", bg=BG, fg=NAVY, font=FONT_B).pack(anchor="w")
        self.t_log = tk.Text(wrap, height=6, state="disabled", wrap="word", font=FONT_S,
                             bg="white", relief="solid", bd=1, highlightthickness=0,
                             padx=8, pady=6)
        self.t_log.pack(fill="x")
        self.t_log.tag_configure("ok", foreground=GREEN)
        self.t_log.tag_configure("bad", foreground=RED_DARK)
        self.t_log.tag_configure("info", foreground=TEXT)

    def show_help(self):
        self.show_guide()

    def show_guide(self, tab=0):
        existing = getattr(self, "guide_win", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            return
        win = tk.Toplevel(self.root)
        self.guide_win = win
        win.title("Kılavuz")
        win.geometry("860x700")
        win.configure(bg=BG)
        tk.Label(win, text="Kılavuz", bg=NAVY, fg="white", font=("Segoe UI", 16, "bold"),
                 anchor="w", padx=18, pady=10).pack(fill="x")
        notebook = ttk.Notebook(win)
        notebook.pack(fill="both", expand=True, padx=12, pady=10)
        for name, sections in GUIDE.items():
            frame = tk.Frame(notebook, bg=CARD)
            box = tk.Text(frame, wrap="word", font=FONT, bg=CARD, relief="flat", padx=16, pady=8,
                          cursor="arrow", highlightthickness=0)
            scroll = ttk.Scrollbar(frame, command=box.yview)
            box.configure(yscrollcommand=scroll.set)
            scroll.pack(side="right", fill="y")
            box.pack(side="left", fill="both", expand=True)
            fill_guide_text(box, sections)
            notebook.add(frame, text="  " + name + "  ")
        notebook.select(tab)
        make_button(win, "Kapat", win.destroy, "soft").pack(pady=(0, 12))


    def update_privacy_hint(self, *_):
        self.lbl_privacy.config(text=PRIVACY_HELP.get(self.v_gizlilik.get(), ""))

    # ----- klasör ve tablo -----
    def choose_folder(self):
        chosen = filedialog.askdirectory(title="Videoların olduğu klasörü seç")
        if not chosen:
            return
        self.store_form()
        self.folder = Path(chosen)
        self.settings["klasor"] = str(self.folder)
        save_settings(self.settings)
        self.load_folder()

    def open_folder(self):
        if self.folder and self.folder.exists() and hasattr(os, "startfile"):
            os.startfile(str(self.folder))

    def reload(self):
        if not self.folder:
            return
        self.store_form()
        self.save_csv()
        self.load_folder()

    def load_folder(self):
        self.current = None
        self.lbl_folder.config(text=str(self.folder))
        videos = sorted(p for p in self.folder.iterdir()
                        if p.is_file() and p.suffix.lower() in EXTENSIONS)
        saved = {(r.get("dosya") or "").strip(): r
                 for r in read_rows(self.folder / "videolar.csv")}
        self.rows = []
        for video in videos:
            old = saved.get(video.name, {})
            row = {c: (old.get(c) or "") for c in COLUMNS}
            row["dosya"] = video.name
            row["gizlilik"] = privacy_label(row["gizlilik"])
            row["cocuklara_yonelik"] = "evet" if yes(row["cocuklara_yonelik"]) else "hayır"
            row["_durum"] = "✔ YouTube'da" if row["yt_link"] else "● Hazır"
            row["_done"] = False
            self.rows.append(row)
        self.tree.delete(*self.tree.get_children())
        for i, row in enumerate(self.rows):
            self.tree.insert("", "end", iid=str(i), values=self.tree_values(row),
                             tags=(status_tag(row["_durum"].lstrip("●✔✖▲ ")),))
        if self.rows:
            self.lbl_empty.place_forget()
            self.tree.selection_set("0")
        else:
            self.lbl_empty.place(relx=0.5, rely=0.45, anchor="center")
            self.clear_form()
        self.update_summary()

    def tree_values(self, row):
        name = row["baslik"] or row["dosya"]
        return (name, row["yayin_tarihi"] or "Hemen", row.get("_durum", ""))

    def update_tree_row(self, idx):
        row = self.rows[idx]
        plain = row.get("_durum", "").lstrip("●✔✖▲ ")
        self.tree.item(str(idx), values=self.tree_values(row), tags=(status_tag(plain),))

    def update_summary(self):
        waiting = sum(1 for r in self.rows if not r["_done"])
        done = sum(1 for r in self.rows if r["_done"])
        self.lbl_summary.config(text=f"{waiting} bekliyor · {done} yüklendi")

    def save_csv(self):
        if self.folder and self.folder.exists():
            try:
                write_rows(self.folder / "videolar.csv",
                           [r for r in self.rows if not r.get("_done")])
            except OSError as err:
                self.log(f"videolar.csv yazılamadı (Excel'de açık olabilir): {err}", "bad")

    # ----- form -----
    def clear_form(self):
        for var in (self.v_baslik, self.v_hashtag, self.v_etiket, self.v_tarih, self.v_kapak):
            var.set("")
        self.t_aciklama.delete("1.0", "end")
        self.lbl_file.config(text="Dosya: -")
        self.t_tiktok.delete("1.0", "end")
        self.t_insta.delete("1.0", "end")

    def store_form(self):
        if self.current is None or self.current >= len(self.rows):
            return
        row = self.rows[self.current]
        row["baslik"] = self.v_baslik.get().strip()
        row["aciklama"] = self.t_aciklama.get("1.0", "end").strip()
        row["hashtagler"] = self.v_hashtag.get().strip()
        row["etiketler"] = self.v_etiket.get().strip()
        row["gizlilik"] = self.v_gizlilik.get() or "özel"
        row["yayin_tarihi"] = self.v_tarih.get().strip()
        row["kapak"] = self.v_kapak.get().strip()
        row["cocuklara_yonelik"] = self.v_kids.get() or "hayır"
        row["platformlar"] = ",".join(k for k, v in self.plat_vars.items() if v.get())
        row["tiktok_metin"] = self.t_tiktok.get("1.0", "end").strip()
        row["instagram_metin"] = self.t_insta.get("1.0", "end").strip()
        self.update_tree_row(self.current)

    def load_form(self):
        row = self.rows[self.current]
        self.lbl_file.config(text=f"Dosya: {row['dosya']}")
        self.v_baslik.set(row["baslik"])
        self.t_aciklama.delete("1.0", "end")
        self.t_aciklama.insert("1.0", row["aciklama"])
        self.v_hashtag.set(row["hashtagler"])
        self.v_etiket.set(row["etiketler"])
        self.v_gizlilik.set(row["gizlilik"])
        self.v_tarih.set(row["yayin_tarihi"])
        self.v_kapak.set(row["kapak"])
        self.v_kids.set(row["cocuklara_yonelik"])
        chosen = platform_list(row["platformlar"])
        for key, var in self.plat_vars.items():
            var.set(1 if key in chosen else 0)
        self.t_tiktok.delete("1.0", "end")
        self.t_tiktok.insert("1.0", row["tiktok_metin"])
        self.t_insta.delete("1.0", "end")
        self.t_insta.insert("1.0", row["instagram_metin"])

    def on_select(self, _event=None):
        selected = self.tree.selection()
        if not selected:
            return
        self.store_form()
        self.current = int(selected[0])
        self.load_form()

    def pick_cover(self):
        if self.current is None:
            return
        start = str(self.folder) if self.folder else None
        chosen = filedialog.askopenfilename(
            title="Kapak resmini seç", initialdir=start,
            filetypes=[("Resim", "*.jpg *.jpeg *.png"), ("Hepsi", "*.*")])
        if chosen:
            path = Path(chosen)
            try:
                self.v_kapak.set(str(path.relative_to(self.folder)))
            except ValueError:
                self.v_kapak.set(str(path))

    def apply_to_all(self):
        if self.current is None:
            return
        self.store_form()
        src = self.rows[self.current]
        if not messagebox.askyesno(
                "Ayarları hepsine uygula",
                "Seçili videonun hashtag, etiket, gizlilik ve çocuklara yönelik "
                "ayarları bekleyen tüm videolara kopyalansın mı?\n\n"
                "Başlık, açıklama ve yayın zamanı değişmez."):
            return
        for i, row in enumerate(self.rows):
            if row["_done"]:
                continue
            for key in ("hashtagler", "etiketler", "gizlilik", "cocuklara_yonelik"):
                row[key] = src[key]
            self.update_tree_row(i)
        self.log("Ayarlar bekleyen tüm videolara uygulandı.", "ok")

    # ----- otomatik takvim -----
    def schedule_dialog(self):
        pending = [i for i, r in enumerate(self.rows) if not r["_done"]]
        if not pending:
            return
        self.store_form()
        win = tk.Toplevel(self.root)
        win.title("Otomatik yayın takvimi")
        win.configure(bg=CARD)
        win.transient(self.root)
        win.grab_set()
        pad = {"padx": 16, "pady": 5}
        tk.Label(win, text="Otomatik yayın takvimi", bg=CARD, fg=NAVY, font=FONT_H).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=16, pady=(14, 0))
        tk.Label(win, text=f"{len(pending)} video, seçtiğin günlere sırayla dağıtılacak.",
                 bg=CARD, fg=MUTED, font=FONT_S).grid(row=1, column=0, columnspan=2,
                                                       sticky="w", padx=16)
        tk.Label(win, text="İlk yayın günü", bg=CARD, fg=NAVY, font=FONT_B).grid(row=2, column=0, sticky="w", **pad)
        e_date = ttk.Entry(win, width=14)
        e_date.insert(0, (date.today() + timedelta(days=1)).isoformat())
        e_date.grid(row=2, column=1, sticky="w", **pad)
        tk.Label(win, text="Yıl-ay-gün biçiminde, örn: 2026-12-14", bg=CARD, fg=MUTED, font=FONT_S).grid(
            row=3, column=1, sticky="w", padx=16)
        tk.Label(win, text="Saat", bg=CARD, fg=NAVY, font=FONT_B).grid(row=4, column=0, sticky="w", **pad)
        e_time = ttk.Entry(win, width=14)
        e_time.insert(0, "18:00")
        e_time.grid(row=4, column=1, sticky="w", **pad)
        tk.Label(win, text="Hangi günler?", bg=CARD, fg=NAVY, font=FONT_B).grid(row=5, column=0, sticky="nw", **pad)
        days_frame = tk.Frame(win, bg=CARD)
        days_frame.grid(row=5, column=1, sticky="w", **pad)
        day_vars = []
        for d, name in enumerate(DAY_NAMES):
            var = tk.IntVar(value=1 if d in (0, 2, 4) else 0)
            tk.Checkbutton(days_frame, text=name, variable=var, bg=CARD, font=FONT,
                           activebackground=CARD).grid(row=d // 4, column=d % 4, sticky="w")
            day_vars.append(var)

        def apply():
            try:
                start = date.fromisoformat(e_date.get().strip())
                weekdays = {d for d, v in enumerate(day_vars) if v.get()}
                times = make_schedule(start, e_time.get(), weekdays, len(pending))
            except ValueError as err:
                messagebox.showerror("Takvim", f"Tarih ya da saat hatalı: {err}", parent=win)
                return
            for idx, stamp in zip(pending, times):
                self.rows[idx]["yayin_tarihi"] = stamp
                self.update_tree_row(idx)
            if self.current is not None:
                self.load_form()
            self.log(f"Takvim uygulandı: {times[0]} ... {times[-1]}", "ok")
            win.destroy()

        buttons = tk.Frame(win, bg=CARD)
        buttons.grid(row=6, column=0, columnspan=2, sticky="e", padx=16, pady=(8, 14))
        make_button(buttons, "Vazgeç", win.destroy, "soft").pack(side="left", padx=6)
        make_button(buttons, "Takvimi uygula", apply, "primary").pack(side="left")

    # ----- yükleme -----
    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.btn_upload.config(state=state)
        self.btn_one.config(state=state)
        self.btn_stop.config(state="normal" if busy else "disabled")
        self.btn_stats.config(state=state)

    def start_upload(self, only_selected):
        if self.busy or not self.rows:
            return
        if not HAVE_GOOGLE:
            messagebox.showerror("Eksik kütüphane", "Google kütüphaneleri kurulu değil.")
            return
        if not (HERE / "client_secret.json").exists():
            messagebox.showerror("Dosya yok",
                                 f"client_secret.json bulunamadı. Şu klasöre koy:\n{HERE}")
            return
        self.store_form()
        if only_selected:
            idxs = [self.current] if self.current is not None else []
        else:
            idxs = [i for i, r in enumerate(self.rows)
                    if not r["_done"] and not r["yt_link"]
                    and "youtube" in platform_list(r["platformlar"])][:max(1, self.v_limit.get())]
        idxs = [i for i in idxs if not self.rows[i]["_done"] and not self.rows[i]["yt_link"]
                and "youtube" in platform_list(self.rows[i]["platformlar"])]
        if not idxs:
            messagebox.showinfo("Yüklenecek video yok",
                                "Seçili videolar YouTube'a zaten yüklenmiş ya da YouTube işaretli değil.")
            return
        if not messagebox.askyesno("Yükle", f"{len(idxs)} video YouTube'a yüklenecek. Devam edilsin mi?"):
            return
        self.save_csv()
        items = [(i, dict(self.rows[i])) for i in idxs]
        self.stop_event.clear()
        self.set_busy(True)
        threading.Thread(target=self.worker, args=(items,), daemon=True).start()

    def worker(self, items):
        put = self.msgs.put
        try:
            service = get_service()
        except Exception as err:
            put(("log", f"Giriş yapılamadı: {err}", "bad"))
            put(("finished",))
            return
        done_folder = self.folder / "yuklenenler"
        for idx, row in items:
            path = self.folder / row["dosya"]
            try:
                body, schedule = build_body(path, row)
            except ValueError as err:
                put(("durum", idx, "✖ Atlandı"))
                put(("log", f"{row['dosya']}: {err}", "bad"))
                continue
            title = body["snippet"]["title"]
            put(("log", f"Yükleniyor: {title}", "info"))
            put(("durum", idx, "▲ Yükleniyor %0"))
            try:
                video_id = upload_video(
                    service, path, body,
                    lambda p, i=idx: (put(("progress", p)), put(("durum", i, f"▲ Yükleniyor %{p}"))),
                    self.stop_event)
            except HttpError as err:
                text = str(err)
                if "uploadLimitExceeded" in text:
                    put(("durum", idx, "✖ Kanal limiti doldu"))
                    put(("log", "YouTube kanalının yükleme limiti doldu. Kanalı telefonla doğrula "
                                "(youtube.com/verify) ya da yaklaşık 24 saat bekle.", "bad"))
                    break
                if "quotaExceeded" in text:
                    put(("durum", idx, "✖ Günlük kota doldu"))
                    put(("log", "Günlük API kotası doldu. Yarın tekrar dene.", "bad"))
                    break
                put(("durum", idx, "✖ Hata"))
                put(("log", f"{row['dosya']}: {err}", "bad"))
                continue
            except RuntimeError:
                put(("durum", idx, "✖ Durduruldu"))
                put(("log", "Yükleme durduruldu.", "bad"))
                break
            except Exception as err:
                put(("durum", idx, "✖ Hata"))
                put(("log", f"{row['dosya']}: {err}", "bad"))
                continue
            link = f"https://youtu.be/{video_id}"
            put(("log", f"Tamam: {link}", "ok"))
            cover = (row.get("kapak") or "").strip()
            if cover:
                cover_path = Path(cover) if Path(cover).is_absolute() else self.folder / cover
                try:
                    set_thumbnail(service, video_id, cover_path)
                    put(("log", "Kapak resmi eklendi.", "ok"))
                except Exception as err:
                    put(("log", f"Kapak eklenemedi (kanalın doğrulanmış olması gerekebilir): {err}", "bad"))
            self.write_log_line(row["dosya"], title, link, schedule)
            if set(platform_list(row.get("platformlar"))) - {"youtube"}:
                put(("yt_link", idx, link))
                continue
            try:
                done_folder.mkdir(exist_ok=True)
                path.rename(done_folder / path.name)
            except OSError as err:
                put(("log", f"Video yüklendi ama taşınamadı: {err}", "bad"))
            put(("done", idx))
        put(("finished",))

    def write_log_line(self, name, title, link, schedule):
        log_path = self.folder / "yukleme_kaydi.csv"
        new_file = not log_path.exists()
        try:
            with open(log_path, "a", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f, delimiter=";")
                if new_file:
                    writer.writerow(["tarih", "dosya", "baslik", "baglanti", "yayin_zamani"])
                writer.writerow([datetime.now().strftime("%Y-%m-%d %H:%M"), name,
                                 title, link, schedule or ""])
        except OSError:
            pass

    # ----- paylaşım paketi -----
    def open_package(self):
        if not self.rows:
            return
        self.store_form()
        self.save_csv()
        pending = [r for r in self.rows if not r["_done"]]
        target = self.folder / "paylasim_paketi.html"
        try:
            target.write_text(build_package_html(pending), encoding="utf-8")
        except OSError as err:
            self.log(f"Paylaşım paketi yazılamadı: {err}", "bad")
            return
        webbrowser.open(target.as_uri())
        self.log("Paylaşım paketi hazırlandı ve tarayıcıda açıldı.", "ok")

    def archive_current(self):
        if self.current is None:
            return
        row = self.rows[self.current]
        if not messagebox.askyesno("Klasörden kaldır",
                                   "Bu video her yerde paylaşıldı ve \"yuklenenler\" klasörüne taşınsın mı?"):
            return
        done = self.folder / "yuklenenler"
        try:
            done.mkdir(exist_ok=True)
            (self.folder / row["dosya"]).rename(done / row["dosya"])
        except OSError as err:
            self.log(f"Taşınamadı: {err}", "bad")
            return
        row["_done"], row["_durum"] = True, "✔ Tamamlandı"
        self.update_tree_row(self.current)
        self.update_summary()
        self.save_csv()

    # ----- kanal istatistikleri -----
    def show_stats(self, data, when=None):
        for key in ("takipci", "izlenme", "video"):
            self.stat_labels[key].config(text=fmt_num(data.get(key)))
        if when:
            self.stats_tip.text = f"{data.get('kanal', '')}  ·  Son güncelleme: {when}"

    def refresh_stats(self):
        if self.busy or self.stats_busy:
            return
        if not HAVE_GOOGLE or not (HERE / "client_secret.json").exists():
            messagebox.showerror("Eksik", "Google kütüphaneleri ya da client_secret.json eksik.")
            return
        self.stats_busy = True
        self.btn_stats.config(text="Güncelleniyor…", state="disabled")
        threading.Thread(target=self.stats_worker, daemon=True).start()

    def stats_worker(self):
        try:
            self.msgs.put(("stats", fetch_stats(get_service())))
        except HttpError as err:
            self.msgs.put(("stats_err", f"İstatistikler alınamadı: {err}"))
        except Exception as err:
            self.msgs.put(("stats_err", f"İstatistikler alınamadı: {err}"))

    def show_recent(self):
        data = self.settings.get("stats")
        if not data:
            messagebox.showinfo("Son videolar", "Önce \"↻ Güncelle\" düğmesine bas.")
            return
        win = tk.Toplevel(self.root)
        win.title("Son videolar")
        win.configure(bg=CARD)
        tk.Label(win, text=f"{data.get('kanal', '')}: son videolar", bg=CARD, fg=NAVY,
                 font=FONT_H).pack(anchor="w", padx=14, pady=(12, 4))
        tree = ttk.Treeview(win, columns=("baslik", "tarih", "izlenme", "begeni", "yorum"),
                            show="headings", height=10)
        for col, text, width in (("baslik", "Başlık", 300), ("tarih", "Tarih", 90),
                                 ("izlenme", "İzlenme", 80), ("begeni", "Beğeni", 70),
                                 ("yorum", "Yorum", 70)):
            tree.heading(col, text=text)
            tree.column(col, width=width, anchor="w" if col == "baslik" else "e")
        for v in data.get("son", []):
            tree.insert("", "end", values=(v["baslik"], v["tarih"], fmt_num(v["izlenme"]),
                                           fmt_num(v["begeni"]), fmt_num(v["yorum"])))
        tree.pack(padx=14, pady=(0, 12))

    # ----- mesajlar -----
    def log(self, text, kind="info"):
        self.t_log.config(state="normal")
        self.t_log.insert("end", f"[{datetime.now().strftime('%H:%M:%S')}] {text}\n", kind)
        self.t_log.see("end")
        self.t_log.config(state="disabled")

    def poll(self):
        try:
            while True:
                msg = self.msgs.get_nowait()
                kind = msg[0]
                if kind == "log":
                    self.log(msg[1], msg[2] if len(msg) > 2 else "info")
                elif kind == "durum":
                    self.rows[msg[1]]["_durum"] = msg[2]
                    self.update_tree_row(msg[1])
                elif kind == "progress":
                    self.progress["value"] = msg[1]
                elif kind == "done":
                    self.rows[msg[1]]["_done"] = True
                    self.rows[msg[1]]["_durum"] = "✔ Yüklendi"
                    self.update_tree_row(msg[1])
                    self.update_summary()
                elif kind == "yt_link":
                    self.rows[msg[1]]["yt_link"] = msg[2]
                    self.rows[msg[1]]["_durum"] = "✔ YouTube'da"
                    self.update_tree_row(msg[1])
                    self.save_csv()
                elif kind == "stats":
                    self.stats_busy = False
                    self.btn_stats.config(text="↻ Güncelle", state="normal")
                    when = datetime.now().strftime("%Y-%m-%d %H:%M")
                    self.settings["stats"], self.settings["stats_zamani"] = msg[1], when
                    save_settings(self.settings)
                    self.show_stats(msg[1], when)
                    self.log("Kanal istatistikleri güncellendi.", "ok")
                elif kind == "stats_err":
                    self.stats_busy = False
                    self.btn_stats.config(text="↻ Güncelle", state="normal")
                    self.log(msg[1], "bad")
                elif kind == "finished":
                    self.set_busy(False)
                    self.progress["value"] = 0
                    self.save_csv()
                    self.update_summary()
        except queue.Empty:
            pass
        self.root.after(150, self.poll)

    def on_close(self):
        if self.busy and not messagebox.askyesno(
                "Çık", "Yükleme sürüyor. Yine de çıkılsın mı?"):
            return
        self.store_form()
        self.save_csv()
        self.root.destroy()


def main():
    root = tk.Tk()

    def show_error(exc, val, tb):
        messagebox.showerror("Hata", "".join(traceback.format_exception(exc, val, tb))[-1500:])

    root.report_callback_exception = show_error
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
