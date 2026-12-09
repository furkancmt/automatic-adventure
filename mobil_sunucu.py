"""Telefondan erişim: bilgisayarda çalışan küçük sunucu (ek paket gerekmez).

mobil.bat'a çift tıkla. Telefon ve bilgisayar AYNI Wi-Fi'da olmalı.
Ekranda görünen adresi telefonun tarayıcısında aç, PIN'i gir.
youtube_yukleyici.py bu dosyayla aynı klasörde durmalı.
"""
import json
import secrets
import shutil
import socket
import sys
import threading
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import youtube_yukleyici as Y

PORT = 8765
STATE = {"running": False, "log": [], "durum": {}, "progress": 0}
STOP = threading.Event()
FOLDER = None
PIN = ""


def setup():
    global FOLDER, PIN
    cfg = Y.load_settings()
    folder = (sys.argv[1] if len(sys.argv) > 1 else cfg.get("klasor")
              or input("Videoların klasörü (yolu yapıştır): ").strip().strip('"'))
    FOLDER = Path(folder)
    if not FOLDER.is_dir():
        sys.exit("Klasör bulunamadı.")
    cfg["klasor"] = str(FOLDER)
    cfg.setdefault("pin", str(secrets.randbelow(900000) + 100000))
    Y.save_settings(cfg)
    PIN = cfg["pin"]


def log(text, kind="info"):
    STATE["log"].append([datetime.now().strftime("%H:%M:%S"), text, kind])
    del STATE["log"][:-60]


def load_rows():
    videos = sorted(p for p in FOLDER.iterdir()
                    if p.is_file() and p.suffix.lower() in Y.EXTENSIONS)
    saved = {(r.get("dosya") or "").strip(): r
             for r in Y.read_rows(FOLDER / "videolar.csv")}
    rows = []
    for video in videos:
        old = saved.get(video.name, {})
        row = {c: (old.get(c) or "") for c in Y.COLUMNS}
        row["dosya"] = video.name
        row["gizlilik"] = Y.privacy_label(row["gizlilik"])
        row["cocuklara_yonelik"] = "evet" if Y.yes(row["cocuklara_yonelik"]) else "hayır"
        rows.append(row)
    return rows


def save_rows(rows):
    names = {r["dosya"] for r in load_rows()}
    clean = [{c: str(r.get(c) or "").strip() for c in Y.COLUMNS}
             for r in rows if r.get("dosya") in names]
    Y.write_rows(FOLDER / "videolar.csv", clean)


def apply_schedule(d):
    rows = load_rows()
    try:
        times = Y.make_schedule(date.fromisoformat(d["start"]), d["time"],
                                {int(x) for x in d["days"]}, len(rows))
    except (KeyError, ValueError) as err:
        raise ValueError(f"Tarih ya da saat hatalı: {err}")
    for row, stamp in zip(rows, times):
        row["yayin_tarihi"] = stamp
    Y.write_rows(FOLDER / "videolar.csv", rows)
    return rows


def set_yt_link(name, link):
    rows = load_rows()
    for row in rows:
        if row["dosya"] == name:
            row["yt_link"] = link
    Y.write_rows(FOLDER / "videolar.csv", rows)


def record(name, title, link, schedule):
    path = FOLDER / "yukleme_kaydi.csv"
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8-sig") as f:
        import csv
        w = csv.writer(f, delimiter=";")
        if new:
            w.writerow(["tarih", "dosya", "baslik", "baglanti", "yayin_zamani"])
        w.writerow([datetime.now().strftime("%Y-%m-%d %H:%M"), name, title, link, schedule or ""])


def worker(rows):
    try:
        service = Y.get_service()
        for row in rows:
            name, path = row["dosya"], FOLDER / row["dosya"]
            try:
                body, schedule = Y.build_body(path, row)
            except ValueError as err:
                STATE["durum"][name] = "✖ Atlandı"
                log(f"{name}: {err}", "bad")
                continue
            title = body["snippet"]["title"]
            log(f"Yükleniyor: {title}")

            def progress(p, n=name):
                STATE["progress"] = p
                STATE["durum"][n] = f"▲ Yükleniyor %{p}"

            try:
                video_id = Y.upload_video(service, path, body, progress, STOP)
            except Y.HttpError as err:
                text = str(err)
                if "uploadLimitExceeded" in text:
                    STATE["durum"][name] = "✖ Kanal limiti doldu"
                    log("YouTube kanalının yükleme limiti doldu. Kanalı telefonla doğrula "
                        "(youtube.com/verify) ya da yaklaşık 24 saat bekle.", "bad")
                    break
                if "quotaExceeded" in text:
                    STATE["durum"][name] = "✖ Günlük kota doldu"
                    log("Günlük API kotası doldu. Yarın tekrar dene.", "bad")
                    break
                STATE["durum"][name] = "✖ Hata"
                log(f"{name}: {err}", "bad")
                continue
            except RuntimeError:
                STATE["durum"][name] = "✖ Durduruldu"
                log("Yükleme durduruldu.", "bad")
                break
            except Exception as err:
                STATE["durum"][name] = "✖ Hata"
                log(f"{name}: {err}", "bad")
                continue
            link = f"https://youtu.be/{video_id}"
            log(f"Tamam: {link}", "ok")
            record(name, title, link, schedule)
            if set(Y.platform_list(row.get("platformlar"))) - {"youtube"}:
                set_yt_link(name, link)
                STATE["durum"][name] = "✔ YouTube'da"
                continue
            (FOLDER / "yuklenenler").mkdir(exist_ok=True)
            path.rename(FOLDER / "yuklenenler" / name)
            STATE["durum"][name] = "✔ Yüklendi"
    except Exception as err:
        log(f"Hata: {err}", "bad")
    finally:
        STATE["running"] = False
        STATE["progress"] = 0


def start_upload(d):
    if STATE["running"]:
        raise ValueError("Yükleme zaten sürüyor")
    if not Y.HAVE_GOOGLE or not (Y.HERE / "client_secret.json").exists():
        raise ValueError("Google kütüphaneleri ya da client_secret.json eksik")
    rows = load_rows()
    names = d.get("dosyalar")
    rows = [r for r in rows if "youtube" in Y.platform_list(r["platformlar"]) and not r["yt_link"]]
    rows = [r for r in rows if r["dosya"] in names] if names else rows[:max(1, int(d.get("limit", 5)))]
    if not rows:
        raise ValueError("Yüklenecek video yok")
    STOP.clear()
    STATE.update(running=True, progress=0, durum={}, log=[])
    threading.Thread(target=worker, args=(rows,), daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, data, ctype="application/json"):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authed(self):
        return secrets.compare_digest(self.headers.get("X-Pin", ""), PIN)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":
            return self.reply(200, PAGE.encode(), "text/html")
        if path == "/kilavuz":
            return self.reply(200, Y.build_guide_html().encode(), "text/html")
        if path in ("/paket", "/video"):
            query = parse_qs(urlparse(self.path).query)
            if not secrets.compare_digest((query.get("pin") or [""])[0], PIN):
                return self.reply(401, {"hata": "PIN yanlış"})
            if path == "/paket":
                link = lambda n: "/video?name=" + quote(n) + "&pin=" + PIN
                return self.reply(200, Y.build_package_html(load_rows(), link).encode(), "text/html")
            name = Path((query.get("name") or [""])[0]).name
            file = FOLDER / name
            if file.suffix.lower() not in Y.EXTENSIONS or not file.is_file():
                return self.reply(404, {"hata": "Video bulunamadı"})
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(file.stat().st_size))
            self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(name))
            self.end_headers()
            with open(file, "rb") as fh:
                shutil.copyfileobj(fh, self.wfile)
            return
        if not self.authed():
            return self.reply(401, {"hata": "PIN yanlış"})
        if path == "/api/videos":
            return self.reply(200, {"rows": load_rows()})
        if path == "/api/status":
            return self.reply(200, STATE)
        if path == "/api/stats":
            try:
                return self.reply(200, Y.fetch_stats(Y.get_service()))
            except Exception as err:
                return self.reply(400, {"hata": f"İstatistikler alınamadı: {err}"})
        self.reply(404, {"hata": "Bulunamadı"})

    def do_POST(self):
        if not self.authed():
            return self.reply(401, {"hata": "PIN yanlış"})
        path = urlparse(self.path).path
        try:
            size = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(size) or b"{}")
            if path == "/api/save":
                save_rows(data.get("rows", []))
                return self.reply(200, {"ok": True})
            if path == "/api/schedule":
                return self.reply(200, {"rows": apply_schedule(data)})
            if path == "/api/upload":
                start_upload(data)
                return self.reply(200, {"ok": True})
            if path == "/api/stop":
                STOP.set()
                return self.reply(200, {"ok": True})
        except ValueError as err:
            return self.reply(400, {"hata": str(err)})
        self.reply(404, {"hata": "Bulunamadı"})

    def do_PUT(self):
        url = urlparse(self.path)
        if url.path != "/api/file" or not self.authed():
            return self.reply(401, {"hata": "PIN yanlış"})
        name = Path(parse_qs(url.query).get("name", [""])[0]).name
        if Path(name).suffix.lower() not in Y.EXTENSIONS:
            return self.reply(400, {"hata": "Desteklenmeyen dosya türü"})
        left = int(self.headers.get("Content-Length", 0))
        tmp = FOLDER / (name + ".part")
        with open(tmp, "wb") as f:
            while left > 0:
                chunk = self.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            tmp.unlink(missing_ok=True)
            return self.reply(400, {"hata": "Yükleme yarım kaldı"})
        tmp.replace(FOLDER / name)
        self.reply(200, {"ok": True})


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


PAGE = r"""<!doctype html><html lang="tr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>YouTube Yükleyici</title>
<style>
:root{--navy:#1B2440;--red:#E5322D;--bg:#F3F5F9;--muted:#6B7385;--bd:#DDE2EC}
*{box-sizing:border-box}body{margin:0;font:16px system-ui,sans-serif;background:var(--bg);color:#1F2430}
header{background:var(--navy);color:#fff;padding:14px 16px;border-bottom:4px solid var(--red)}
header b{font-size:20px}header small{display:block;color:#AEB8D4}
main{padding:12px;max-width:720px;margin:auto}
.card{background:#fff;border:1px solid var(--bd);border-radius:12px;padding:12px;margin-bottom:10px}
button{font:inherit;font-weight:600;border:0;border-radius:10px;padding:12px 14px;background:#E6EBF7;color:var(--navy)}
button.p{background:var(--red);color:#fff}button:disabled{opacity:.5}
.row{display:flex;gap:8px;flex-wrap:wrap}.row>*{flex:1}
label{display:block;font-weight:600;margin-top:10px;color:var(--navy)}
small.h{display:block;color:var(--muted);font-weight:400}
input,textarea,select{width:100%;font:inherit;padding:10px;border:1px solid var(--bd);border-radius:8px;background:#fff}
.v{display:flex;justify-content:space-between;gap:8px;cursor:pointer}
.s{font-size:14px;color:var(--muted)}.ok{color:#1E9E5A}.bad{color:#C4241F}.w{color:#2F6FED}
#bar{height:8px;background:#E6EBF7;border-radius:4px;overflow:hidden;margin-top:10px}
#bar i{display:block;height:100%;width:0;background:var(--red)}
#log{font-size:13px;max-height:200px;overflow:auto;margin-top:6px}
dialog{border:0;border-radius:12px;width:min(92vw,420px)}
.days label{display:inline-block;margin:6px 10px 0 0;font-weight:400}.days input{width:auto}
</style></head><body>
<header><b>▶ YouTube Yükleyici</b><small>Bilgisayarındaki videoları telefonundan yönet</small></header>
<main>
<div class="card">
<div class="row"><button class="p" id="up">▶ Videoları yükle</button><button id="stop">Durdur</button></div>
<div class="row" style="margin-top:8px"><button id="sch">Otomatik takvim</button><button id="add">Telefondan video ekle</button></div>
<button id="pkg" style="width:100%;margin-top:8px">Paylaşım paketi (TikTok / Instagram metinleri)</button>
<button id="gd" style="width:100%;margin-top:8px">Kurulum ve kullanım kılavuzu</button>
<input type="file" id="file" accept="video/*" multiple hidden>
<div id="bar"><i></i></div><div class="s" id="sum" style="margin-top:6px"></div></div>
<div class="card"><div class="row" style="text-align:center">
<div><b id="st1" style="font-size:20px">—</b><div class="s">Takipçi</div></div>
<div><b id="st2" style="font-size:20px">—</b><div class="s">Toplam izlenme</div></div>
<div><b id="st3" style="font-size:20px">—</b><div class="s">Video</div></div></div>
<button id="stb" style="width:100%;margin-top:10px">↻ İstatistikleri güncelle</button></div>
<div id="list"></div>
<div class="card"><b>Ne oluyor?</b><div id="log"></div></div>
</main>
<dialog id="dlg"><b>Otomatik yayın takvimi</b>
<label>İlk yayın günü<input type="date" id="d1"></label>
<label>Saat<input type="time" id="d2" value="18:00"></label>
<div class="days" id="d3"></div>
<div class="row" style="margin-top:14px"><button id="dx">Vazgeç</button><button class="p" id="dok">Uygula</button></div></dialog>
<script>
let PIN=localStorage.pin||"",rows=[],openName=null,last="",lastSt={},was=false;
const $=s=>document.querySelector(s);
function h(t,a={},...k){const e=document.createElement(t);Object.assign(e,a);k.flat().forEach(x=>e.append(x));return e}
async function api(p,o={},n=0){
 const r=await fetch(p,{...o,headers:{"X-Pin":PIN,"Content-Type":"application/json"}});
 if(r.status==401&&n<3){PIN=prompt("PIN (bilgisayardaki siyah pencerede yazıyor):")||"";localStorage.pin=PIN;return api(p,o,n+1)}
 const d=await r.json();if(!r.ok)throw new Error(d.hata||"Hata");return d}
const F=[["baslik","Başlık","Boşsa dosya adı kullanılır"],["aciklama","Açıklama","Videonun altında görünen yazı","t"],
["hashtagler","Hashtagler","Virgülle yaz: çocuk, hikaye, eğitim"],["etiketler","Etiketler","Görünmez anahtar kelimeler, virgülle"],
["gizlilik","Gizlilik","Özel: sadece sen · Liste dışı: linki bilen · Herkese açık: herkes","s"],
["yayin_tarihi","Yayın zamanı","Boşsa hemen yüklenir, doluysa o saatte yayınlanır","d"],
["cocuklara_yonelik","Çocuklara yönelik mi?","YouTube her video için bildirmeni ister","k"],
["platformlar","Platformlar","Virgülle yaz: youtube, tiktok, instagram (boşsa sadece youtube)"],
["tiktok_metin","TikTok metni","Boşsa başlık ve hashtaglerden otomatik hazırlanır","t"],
["instagram_metin","Instagram metni","Boşsa başlık, açıklama ve hashtaglerden otomatik hazırlanır","t"]];
function opts(list,v){return list.map(o=>h("option",{value:o,textContent:o,selected:v==o}))}
function form(r){const f=h("div");
 F.forEach(([k,n,hint,t])=>{let i;
  if(t=="t")i=h("textarea",{rows:3,value:r[k]||""});
  else if(t=="s")i=h("select",{},opts(["özel","liste dışı","herkese açık"],r[k]));
  else if(t=="k")i=h("select",{},opts(["hayır","evet"],r[k]));
  else if(t=="d"){i=h("input",{type:"datetime-local",value:(r[k]||"").replace(" ","T")});i.oninput=e=>r[k]=e.target.value.replace("T"," ")}
  else i=h("input",{value:r[k]||""});
  if(t!="d")i.oninput=e=>r[k]=e.target.value;
  f.append(h("label",{},n,h("small",{className:"h"},hint)),i)});
 f.append(h("button",{className:"p",style:"margin-top:12px;width:100%",textContent:"Kaydet",onclick:save}));return f}
function render(st){lastSt=st||lastSt;const L=$("#list");L.replaceChildren();
 rows.forEach(r=>{const d=(lastSt.durum||{})[r.dosya]||"● Hazır";
  const c=d[0]=="✔"?"ok":d[0]=="✖"?"bad":d[0]=="▲"?"w":"";const card=h("div",{className:"card"});
  card.append(h("div",{className:"v",onclick:()=>{openName=openName==r.dosya?null:r.dosya;render()}},
   h("div",{},h("b",{},r.baslik||r.dosya),h("div",{className:"s"},r.yayin_tarihi||"Hemen yayınla")),
   h("div",{className:"s "+c},d)));
  if(openName==r.dosya)card.append(form(r));L.append(card)});
 $("#sum").textContent=rows.length?rows.length+" video bekliyor":"Klasörde video yok. \"Telefondan video ekle\" ile ekleyebilirsin."}
async function load(){rows=(await api("/api/videos")).rows;render()}
async function save(){await api("/api/save",{method:"POST",body:JSON.stringify({rows})});$("#sum").textContent="Kaydedildi ✔"}
$("#up").onclick=async()=>{if(!confirm("Videolar YouTube'a yüklensin mi? (en fazla 5)"))return;
 try{await save();await api("/api/upload",{method:"POST",body:JSON.stringify({limit:5})});poll(true)}catch(e){alert(e.message)}};
const fmt=n=>n==null?"Gizli":n.toLocaleString("tr-TR");
$("#stb").onclick=async()=>{$("#stb").disabled=true;
 try{const s=await api("/api/stats");$("#st1").textContent=fmt(s.takipci);$("#st2").textContent=fmt(s.izlenme);$("#st3").textContent=fmt(s.video)}
 catch(e){alert(e.message)}$("#stb").disabled=false};
$("#gd").onclick=()=>{location.href="/kilavuz"};
$("#pkg").onclick=()=>{location.href="/paket?pin="+encodeURIComponent(PIN)};
$("#stop").onclick=()=>api("/api/stop",{method:"POST",body:"{}"});
$("#add").onclick=()=>$("#file").click();
$("#file").onchange=async e=>{for(const f of e.target.files){
 await new Promise((ok,no)=>{const x=new XMLHttpRequest();x.open("PUT","/api/file?name="+encodeURIComponent(f.name));
  x.setRequestHeader("X-Pin",PIN);x.upload.onprogress=v=>$("#bar i").style.width=(v.loaded/v.total*100)+"%";
  x.onload=()=>x.status==200?ok():no();x.onerror=no;x.send(f)}).catch(()=>alert("Eklenemedi: "+f.name))}
 e.target.value="";$("#bar i").style.width="0";await load()};
["Pzt","Sal","Çar","Per","Cum","Cmt","Paz"].forEach((n,i)=>$("#d3").append(h("label",{},h("input",{type:"checkbox",value:i,checked:[0,2,4].includes(i)}),n)));
$("#sch").onclick=()=>{const t=new Date(Date.now()+864e5);$("#d1").value=t.toISOString().slice(0,10);$("#dlg").showModal()};
$("#dx").onclick=()=>$("#dlg").close();
$("#dok").onclick=async()=>{try{const days=[...document.querySelectorAll("#d3 input:checked")].map(x=>x.value);
 rows=(await api("/api/schedule",{method:"POST",body:JSON.stringify({start:$("#d1").value,time:$("#d2").value,days})})).rows;
 $("#dlg").close();render()}catch(e){alert(e.message)}};
async function poll(){try{const s=await api("/api/status");$("#bar i").style.width=s.progress+"%";$("#up").disabled=s.running;
 $("#log").replaceChildren(...s.log.map(([t,m,k])=>h("div",{className:k=="ok"?"ok":k=="bad"?"bad":""},`[${t}] ${m}`)));
 if(was&&!s.running)await load();was=s.running;
 const j=JSON.stringify(s.durum);if(j!=last&&!document.activeElement.matches("input,textarea,select")){last=j;render(s)}}catch(e){}
 setTimeout(poll,2000)}
load().then(poll).catch(e=>{$("#sum").textContent=e.message});
</script></body></html>"""


def main():
    setup()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print("=" * 50)
    print("Telefonunun tarayıcısında şu adresi aç:")
    print(f"   http://{local_ip()}:{PORT}")
    print(f"PIN: {PIN}")
    print("Telefon ve bilgisayar aynı Wi-Fi'da olmalı. Kapatmak için bu pencereyi kapat.")
    print("=" * 50)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
