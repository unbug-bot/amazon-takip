#!/usr/bin/env python3
"""
Ortak kütüphane: ayrıştırma (fiyat, beden, parfüm), Amazon sayfa okuma ve veritabanı kaydı.
Hem GitHub (takip.py) hem Mac (mac.py -> takip.py) bu dosyayı kullanır. Tek başına çalıştırılmaz.
"""
from __future__ import annotations

import html as htmllib
import json
import re
import sqlite3
import urllib.parse
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.yaml"
DB_PATH = ROOT / "veri.db"
LOG_PATH = ROOT / "takip.log"
BASE = "https://www.amazon.com.tr"

STOK_YOK_IFADELERI = ("mevcut değil", "stokta yok", "tükendi", "currently unavailable")


class DogrulamaGerekli(Exception):
    """Amazon CAPTCHA gösterdi."""


class LimitAsildi(Exception):
    """Bir çalıştırmadaki sayfa yükleme sınırı doldu."""


# ---------------------------------------------------------------- yardımcılar

def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    with LOG_PATH.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("İ", "i").lower()).strip()


def parse_price(text: str | None) -> float | None:
    """'1.299,90 TL' -> 1299.9"""
    if not text:
        return None
    t = re.sub(r"[^\d,\.]", "", text)
    if not t:
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        return float(t)
    except ValueError:
        return None


def tl(x: float | None) -> str:
    if x is None:
        return "-"
    s = f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return s + " TL"


def beden_uyar(etiket: str | None, kural: dict) -> bool:
    s = norm(etiket)
    if not s:
        return False
    if kural["tip"] == "bel_boy":
        # "34/34", "W34 L34", "34W x 34L", "Bel 34 Boy 34" -> [34, 34]
        sayilar = [int(n) for n in re.findall(r"\d+", s)]
        return sayilar == [int(kural["bel"]), int(kural["boy"])]
    if kural["tip"] == "harf":
        s2 = re.sub(r"\s*-\s*|\s+", "-", s)
        for a in kural["esdegerler"]:
            a2 = re.sub(r"\s*-\s*|\s+", "-", norm(a))
            # (?<![a-z0-9]) sayesinde 'xxl', 'xxxl' içinde eşleşmez
            if re.search(r"(?<![a-z0-9])" + re.escape(a2) + r"(?![a-z0-9])", s2):
                return True
        return False
    raise ValueError(f"Bilinmeyen beden tipi: {kural['tip']}")


BEL_BOY_DESENLERI = (
    r"\bW\s*(\d{2})\s*[xX×/\-]?\s*L\s*(\d{2})\b",       # W34 x L34, W34L34
    r"\b(\d{2})\s*W\s*[xX×/\-]?\s*(\d{2})\s*L\b",       # 34W x 34L
    r"(?<![\d.,/])(\d{2})\s*/\s*(\d{2})(?![\d/])",          # 34/34
)


def basliktan_beden(baslik: str, kural: dict) -> str | None:
    """Varyantı olmayan (tek bedenli) ilanlarda bedeni başlıktan bulur."""
    if not baslik:
        return None
    if kural["tip"] == "bel_boy":
        hedef = (int(kural["bel"]), int(kural["boy"]))
        for desen in BEL_BOY_DESENLERI:
            for m in re.finditer(desen, baslik, re.I):
                if (int(m.group(1)), int(m.group(2))) == hedef:
                    return m.group(0).strip()
        return None
    if kural["tip"] == "harf":
        s = re.sub(r"\s*-\s*|\s+", "-", norm(baslik))
        for a in kural["esdegerler"]:
            a2 = re.sub(r"\s*-\s*|\s+", "-", norm(a))
            if re.search(r"(?<![a-z0-9])" + re.escape(a2) + r"(?![a-z0-9])", s):
                return a.upper()
    return None


# ---- parfüm eşleştirme -------------------------------------------------
_HARF = "a-zçğıöşü"
_AKSAN = str.maketrans("âàáäéèêëîíìïôóòûúùñ’‘`´", "aaaaeeeeiiiiooouuun" + "'" * 4)
PARFUM_ORTAK_HARIC = (
    "muadil", "esintili", "esans", "esansı", "inspired", "benzeri", "alternatif", "decant",
    "bölünmüş", "dolum", "numune", "sample", "set", "seti", "kofre", "gift", "deo", "deodorant",
    "after shave", "aftershave", "shower", "duş", "body", "losyon", "balm", "stick", "sabun", "soap",
    "edt", "eau de toilette", "toilette", "cologne", "kolonya",
)


def _sade(s: str) -> str:
    """'La Nuit de L’Homme EDP100ml' -> 'la nuit de l homme edp100ml' (Türkçe harfler korunur)."""
    s = norm(s).translate(_AKSAN).replace("'", " ")
    return re.sub(rf"[^0-9{_HARF}]+", " ", s).strip()


def _kelime_var(sade: str, k: str) -> bool:
    return re.search(rf"(?<![{_HARF}]){re.escape(_sade(k))}(?![{_HARF}])", sade) is not None


def parfum_etiketi(baslik: str, kural: dict) -> str | None:
    """Başlık tam istenen parfümse 'EDP 100 ml' gibi bir etiket, değilse None döndürür.
    kural: gerekli (sıkıştırılmış başlıkta hepsi geçmeli), haric (ek kelimeler),
           konsantrasyon: 'serbest' | 'edp' (EDP yazmalı) | 'edp_parfum' (EDP ya da Parfum yazmalı)."""
    sade = _sade(baslik)
    bitisik = sade.replace(" ", "")
    if not all(_sade(g).replace(" ", "") in bitisik for g in kural["gerekli"]):
        return None
    if any(_kelime_var(sade, k) for k in (*PARFUM_ORTAK_HARIC, *kural.get("haric", []))):
        return None
    edp = _kelime_var(sade, "edp") or _kelime_var(sade, "eau de parfum")
    parfum = not edp and (_kelime_var(sade, "parfum") or _kelime_var(sade, "extrait"))
    if kural.get("konsantrasyon") == "edp_parfum" and not (edp or parfum):
        return None
    if kural.get("konsantrasyon") == "edp" and not edp:
        return None
    parca = []
    if "elixir" in bitisik:
        parca.append("Elixir")
    elif "leparfum" in bitisik:
        parca.append("Le Parfum")
    elif edp:
        parca.append("EDP")
    elif parfum:
        parca.append("Parfum")
    m = re.search(r"(\d{1,3})\s*ml(?![a-z])", sade)
    if m:
        parca.append(f"{int(m.group(1))} ml")
    if _kelime_var(sade, "tester"):
        parca.append("Tester")
    return " ".join(parca)


_TIRNAK = str.maketrans("’‘`´", "''''")
_AKSAN_CASE = str.maketrans("âàáäéèêëîíìïôóòûúùñÂÀÁÄÉÈÊËÎÍÌÏÔÓÒÛÚÙÑ’‘`´",
                            "aaaaeeeeiiiiooouuunAAAAEEEEIIIIOOOUUUN''''")
_HARF_GRUP = {"i": "iIİ", "ı": "ıI", "ğ": "ğĞ", "ü": "üÜ", "ş": "şŞ", "ö": "öÖ", "ç": "çÇ"}
_TEK_OLCU_RE = re.compile(r"^(?:w|l|bel|boy|waist|length)?\s*\d{2}\s*(?:w|l)?$")


def _saat_marka_baslikta(baslik: str, k: str) -> bool:
    """Saat markasını kelime sınırıyla eşleştirir; Amazon arama başlıklarındaki
    bitişik marka+model yazımlarını ('SeikoSNKL50K1', 'OrientJapon') de tanır."""
    if _kelime_var(_sade(baslik), k):
        return True
    b = (baslik or "").translate(_AKSAN_CASE)
    ks = _sade(k)
    k_pat = "".join(
        f"[{_HARF_GRUP[c]}]" if c in _HARF_GRUP else (
            f"[{c.lower()}{c.upper()}]" if c.isalpha() else (
                r"[^a-zA-Z0-9çğıöşüÇĞİÖŞÜ]+" if c == " " else re.escape(c)
            )
        )
        for c in ks
    )
    pat = rf"(?<![a-zA-ZçğıöşüÇĞİÖŞÜ]){k_pat}(?=[A-ZÇĞİÖŞÜ0-9]|[^a-zA-ZçğıöşüÇĞİÖŞÜ]|$)"
    return re.search(pat, b) is not None


def baslik_uygun(baslik: str, takip: dict) -> bool:
    if takip.get("parfum"):
        return parfum_etiketi(baslik, takip["parfum"]) is not None
    t = norm(baslik).translate(_TIRNAK)
    if takip.get("saat"):
        for grup in takip.get("baslikta_gerekli", []):
            if not any(_saat_marka_baslikta(baslik, k) for k in grup):
                return False
    else:
        for grup in takip.get("baslikta_gerekli", []):
            if not any(norm(k).translate(_TIRNAK) in t for k in grup):
                return False
    return not any(norm(k).translate(_TIRNAK) in t for k in takip.get("baslikta_olmamali", []))


def marka_uygun(byline: str, takip: dict) -> bool:
    markalar = takip.get("markalar")
    if not markalar:
        return True
    b = norm(byline).translate(_TIRNAK)
    if not b:
        return True  # sayfada marka satırı yok; başlık/arama marka filtresine güveniyoruz
    b_duz = b.replace("'", "")
    for m in markalar:
        mn = norm(m).translate(_TIRNAK)
        if re.search(r"(?<!\w)" + re.escape(mn) + r"(?!\w)", b):
            return True
        m_duz = mn.replace("'", "")
        if m_duz and re.search(r"(?<!\w)" + re.escape(m_duz) + r"(?!\w)", b_duz):
            return True
    return False


def varyantlari_cikar(sayfa_html: str) -> dict[str, list[str]]:
    """Ürün sayfasındaki twister verisinden {çocuk_asin: [beden, renk, ...]}."""
    for kaynak in (sayfa_html, htmllib.unescape(sayfa_html)):
        m = re.search(r'"dimensionValuesDisplayData"\s*:\s*(\{.*?\})', kaynak, re.S)
        if not m:
            continue
        try:
            veri = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        return {a: ([d] if isinstance(d, str) else [str(x) for x in d]) for a, d in veri.items()}
    return {}


def varyant_uyar(degerler: list[str], kural: dict) -> bool:
    """Her boyut değeri tek tek, sonra ikili birleşimleri denenir.
    Böylece renk adındaki sayılar ('Indigo 501', 'Mavi 34') bel/boy eşleşmesini bozmaz,
    bel ve boy ayrı boyutlarda olsa da ('34W', '34L') eşleşir."""
    if any(beden_uyar(d, kural) for d in degerler):
        return True
    for i in range(len(degerler)):
        for j in range(i + 1, len(degerler)):
            if kural["tip"] == "bel_boy" and not (
                    _TEK_OLCU_RE.fullmatch(norm(degerler[i])) and _TEK_OLCU_RE.fullmatch(norm(degerler[j]))):
                continue
            if beden_uyar(degerler[i] + " " + degerler[j], kural):
                return True
    return False


def parent_asin_bul(sayfa_html: str) -> str | None:
    m = re.search(r'"parentAsin"\s*:\s*"([A-Z0-9]{10})"', sayfa_html)
    return m.group(1) if m else None


# ---------------------------------------------------------------- sayfa JS'leri

ARAMA_JS = r"""
() => [...document.querySelectorAll('div[data-component-type="s-search-result"][data-asin]')]
  .map(el => {
    const t = s => { const e = el.querySelector(s); return e ? (e.innerText || e.textContent || '').replace(/\s+/g,' ').trim() : ''; };
    return {
      asin: el.getAttribute('data-asin'),
      baslik: t('[data-cy="title-recipe"]') || t('h2'),
      fiyat: t('.a-price:not(.a-text-price) .a-offscreen'),
      liste: t('.a-price.a-text-price .a-offscreen'),
    };
  })
  .filter(x => /^[A-Z0-9]{10}$/.test(x.asin))
"""

URUN_JS = r"""
() => {
  const q = s => document.querySelector(s);
  const t = s => { const e = q(s); return e ? e.textContent.replace(/\s+/g,' ').trim() : ''; };
  const fiyatSec = [
    '#corePriceDisplay_desktop_feature_div .priceToPay .a-offscreen',
    '#corePriceDisplay_desktop_feature_div .a-price:not(.a-text-price) .a-offscreen',
    '#corePrice_feature_div .a-price:not(.a-text-price) .a-offscreen',
    '.apexPriceToPay .a-offscreen',
    '#price_inside_buybox', '#priceblock_dealprice', '#priceblock_ourprice'
  ];
  let fiyat = '';
  for (const s of fiyatSec) { const v = t(s); if (v) { fiyat = v; break; } }
  const asinInput = q('input#ASIN') || q('input[name="ASIN"]');
  const canon = (q('link[rel="canonical"]')?.getAttribute('href') || '').match(/\/dp\/([A-Z0-9]{10})/);
  const secili_beden = [];
  const ekle = v => { const s = (v || '').replace(/\s+/g, ' ').trim(); if (s && !secili_beden.includes(s)) secili_beden.push(s); };
  document.querySelectorAll(
    '#inline-twister-expanded-dimension-text-size_name, ' +
    '#inline-twister-expanded-dimension-text-waist_size, ' +
    '#inline-twister-expanded-dimension-text-inseam_length, ' +
    '#variation_size_name .selection, ' +
    '#variation_waist_size .selection, ' +
    '#variation_inseam_length .selection'
  ).forEach(e => ekle(e.textContent));
  const sel = q('#native_dropdown_selected_size_name');
  if (sel && sel.selectedIndex >= 0) {
    const o = sel.options[sel.selectedIndex];
    if (o && o.value && !o.value.startsWith('-1')) ekle(o.textContent);
  }
  return {
    baslik: t('#productTitle'),
    marka: t('#bylineInfo'),
    fiyat,
    liste: t('#corePriceDisplay_desktop_feature_div .basisPrice .a-offscreen')
        || t('#corePrice_feature_div .a-text-price .a-offscreen'),
    stok: t('#availability'),
    sepet: !!q('#add-to-cart-button'),
    sayfa_asin: ((asinInput && asinInput.value) || (canon && canon[1]) || '').trim(),
    secili_beden,
    twister_var: !!q('#twister, #twister_feature_div, #inline-twister-row-size_name, #variation_size_name, #native_dropdown_selected_size_name'),
  };
}
"""

# Twister JSON bulunamazsa yedek: beden açılır listesi / satır içi beden kutuları
VARYANT_JS = r"""
() => {
  const out = [];
  document.querySelectorAll('#native_dropdown_selected_size_name option').forEach(o => {
    const p = (o.value || '').split(',');
    if (p.length > 1 && /^[A-Z0-9]{10}$/.test(p[1])) out.push({asin: p[1], etiket: o.textContent.trim()});
  });
  document.querySelectorAll('[id^="inline-twister-row-size_name"] li[data-asin], #tp-inline-twister-dim-values-container li[data-asin]')
    .forEach(li => {
      const a = li.getAttribute('data-asin');
      if (a && /^[A-Z0-9]{10}$/.test(a)) out.push({asin: a, etiket: (li.innerText || li.textContent).trim().split('\n')[0]});
    });
  return out;
}
"""


# ---------------------------------------------------------------- sayfa okuma

def urun_sayfasi(tr, asin: str) -> dict | None:
    tr.git(f"{BASE}/dp/{asin}?th=1&psc=1")
    b = tr.page.evaluate(URUN_JS)
    if not b["baslik"]:
        return None
    fiyat = parse_price(b["fiyat"])
    stok = norm(b["stok"])
    if any(k in stok for k in STOK_YOK_IFADELERI):
        stokta = False
    else:
        stokta = bool(b["sepet"]) and fiyat is not None
    return {"baslik": b["baslik"], "marka": b["marka"], "fiyat": fiyat,
            "liste": parse_price(b["liste"]), "stokta": stokta,
            "sayfa_asin": b.get("sayfa_asin", ""),
            "secili_beden": b.get("secili_beden") or [],
            "twister_var": bool(b.get("twister_var")),
            "html": tr.page.content()}


def beden_dogrula(asin: str, b: dict, kural: dict) -> tuple[bool, str]:
    """Açılan ürün sayfasında gerçekten istenen bedenin seçili/yüklü olduğunu doğrular.
    Amazon stokta olmayan çocuk ASIN'i başka bedene yönlendirebildiği için şarttır."""
    sayfa_asin = (b.get("sayfa_asin") or "").strip()
    secili = [x for x in (b.get("secili_beden") or []) if x]
    if secili:
        if varyant_uyar(secili, kural):
            return True, ""
        return False, f"seçili beden uymuyor ({' / '.join(secili)})"
    varyantlar = varyantlari_cikar(b.get("html", ""))
    aktif_asin = sayfa_asin or asin
    if varyantlar:
        if aktif_asin in varyantlar and varyant_uyar(varyantlar[aktif_asin], kural):
            return True, ""
        return False, f"yüklü varyant uymuyor ({aktif_asin})"
    if b.get("twister_var"):
        return False, "beden seçili değil"
    if sayfa_asin and sayfa_asin != asin:
        return False, f"başka ASIN'e yönlendi ({sayfa_asin})"
    if basliktan_beden(b.get("baslik") or "", kural):
        return True, ""
    return False, "sayfada beden doğrulanamadı"


def _ara(tr, takip: dict, sorgu: str, sayfa: int, marka_filtre: bool) -> list[dict]:
    params = {"k": sorgu, "page": sayfa}
    if marka_filtre:
        params["rh"] = "p_89:" + "|".join(takip["markalar"])
    tr.git(f"{BASE}/s?" + urllib.parse.urlencode(params))
    return tr.page.evaluate(ARAMA_JS)


# ---------------------------------------------------------------- veritabanı

SCHEMA = """
CREATE TABLE IF NOT EXISTS urunler(
  asin TEXT PRIMARY KEY, takip_id TEXT, parent_asin TEXT, baslik TEXT, beden TEXT,
  son_fiyat REAL, en_dusuk REAL, liste_fiyati REAL, stokta INTEGER,
  ilk_gorulme TEXT, son_kontrol TEXT, aktif INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS gecmis(asin TEXT, ts TEXT, fiyat REAL, stokta INTEGER);
CREATE TABLE IF NOT EXISTS taranan(asin TEXT PRIMARY KEY, takip_id TEXT, ts TEXT, beden_var INTEGER);
CREATE INDEX IF NOT EXISTS gecmis_asin ON gecmis(asin);
"""


def db_baglan() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def kaydet(con, takip, ayarlar, olaylar, *, asin, parent, baslik, beden,
           fiyat, liste, stokta, yeni_beden=False) -> None:
    simdi = datetime.now().isoformat(timespec="seconds")
    eski = con.execute("SELECT * FROM urunler WHERE asin=?", (asin,)).fetchone()
    hedef = takip.get("hedef_fiyat")
    esik = float(ayarlar["min_indirim_yuzde"])
    nedenler: list[str] = []

    if eski is None:
        if stokta and yeni_beden:
            nedenler.append("STOĞA GİRDİ (yeni beden)")
        if stokta and hedef and fiyat is not None and fiyat <= hedef:
            nedenler.append(f"HEDEF FİYAT ≤ {tl(hedef)}")
        if ayarlar.get("yeni_urun_bildir") and stokta and not nedenler:
            nedenler.append("YENİ ÜRÜN")
        con.execute(
            "INSERT INTO urunler(asin,takip_id,parent_asin,baslik,beden,son_fiyat,en_dusuk,"
            "liste_fiyati,stokta,ilk_gorulme,son_kontrol,aktif) VALUES(?,?,?,?,?,?,?,?,?,?,?,1)",
            (asin, takip["id"], parent, baslik, beden, fiyat,
             fiyat if (stokta and fiyat is not None) else None,
             liste, int(stokta), simdi, simdi))
    else:
        eski_fiyat, eski_min, eski_stok = eski["son_fiyat"], eski["en_dusuk"], bool(eski["stokta"])
        if takip.get("beden") and stokta and not eski_stok:
            nedenler.append("STOĞA GİRDİ")
        if stokta and fiyat is not None:
            if eski_fiyat and fiyat <= eski_fiyat * (1 - esik / 100):
                nedenler.append(f"İNDİRİM %{(1 - fiyat / eski_fiyat) * 100:.0f} "
                                f"({tl(eski_fiyat)} → {tl(fiyat)})")
            elif eski_min and fiyat < eski_min * 0.99:
                nedenler.append(f"EN DÜŞÜK FİYAT (önceki en düşük {tl(eski_min)})")
            if hedef and fiyat <= hedef and not (eski_stok and eski_fiyat is not None and eski_fiyat <= hedef):
                nedenler.append(f"HEDEF FİYAT ≤ {tl(hedef)}")
        yeni_min = eski_min
        if stokta and fiyat is not None:
            yeni_min = fiyat if eski_min is None else min(eski_min, fiyat)
        con.execute(
            "UPDATE urunler SET baslik=COALESCE(NULLIF(?,''),baslik), beden=COALESCE(?,beden),"
            " son_fiyat=COALESCE(?,son_fiyat), en_dusuk=?, liste_fiyati=COALESCE(?,liste_fiyati),"
            " stokta=?, son_kontrol=? WHERE asin=?",
            (baslik, beden, fiyat, yeni_min, liste, int(stokta), simdi, asin))

    con.execute("INSERT INTO gecmis VALUES(?,?,?,?)", (asin, simdi, fiyat, int(stokta)))
    con.commit()
    if nedenler:
        url = f"{BASE}/dp/{asin}" + ("?th=1&psc=1" if beden else "")
        olaylar.append({"takip": takip["ad"], "baslik": baslik, "beden": beden,
                        "fiyat": fiyat, "url": url, "nedenler": nedenler})
        log(f"  >> {', '.join(nedenler)} | {baslik[:60]} {beden or ''} | {tl(fiyat)}")


def taranma_kaydi(con, asin, takip_id, beden_var) -> None:
    con.execute("INSERT OR REPLACE INTO taranan VALUES(?,?,?,?)",
                (asin, takip_id, datetime.now().isoformat(timespec="seconds"), int(beden_var)))
    con.commit()


def yakin_zamanda_tarandi(con, asin, gun) -> bool:
    r = con.execute("SELECT ts FROM taranan WHERE asin=?", (asin,)).fetchone()
    return bool(r) and datetime.fromisoformat(r["ts"]) > datetime.now() - timedelta(days=gun)


# ---------------------------------------------------------------- takip türleri

def filtreyi_uygula(con, takip) -> None:
    """config'deki başlık filtreleri değişince artık uymayan kayıtları pasifleştirir
    ve kuyruktaki uyumsuz adayları temizler."""
    satirlar = con.execute("SELECT asin, baslik FROM urunler WHERE takip_id=? AND aktif=1",
                           (takip["id"],)).fetchall()
    dis = [s["asin"] for s in satirlar if not baslik_uygun(s["baslik"] or "", takip)]
    if dis:
        con.executemany("UPDATE urunler SET aktif=0 WHERE asin=?", [(a,) for a in dis])
        con.commit()
        log(f"  filtreye artık uymayan {len(dis)} kayıt takipten çıkarıldı")
    adaylar = con.execute("SELECT asin, baslik FROM adaylar WHERE takip_id=?",
                          (takip["id"],)).fetchall()
    dis_aday = [a["asin"] for a in adaylar if not baslik_uygun(a["baslik"] or "", takip)]
    if dis_aday:
        con.executemany("DELETE FROM adaylar WHERE asin=?", [(a,) for a in dis_aday])
        con.commit()
        log(f"  filtreye artık uymayan {len(dis_aday)} aday kuyruktan silindi")

def guvenli(fn, *a, **k):
    """Tek ürün hatası tüm çalıştırmayı durdurmasın."""
    try:
        return fn(*a, **k)
    except (DogrulamaGerekli, LimitAsildi):
        raise
    except Exception as e:
        log(f"  ürün hatası: {e!r}")
        return None


def _kesfet(tr, con, takip, ayarlar, olaylar, asin, kural, gun) -> None:
    b = urun_sayfasi(tr, asin)
    if not b:
        taranma_kaydi(con, asin, takip["id"], False)
        return
    sayfa = b["html"]
    parent = parent_asin_bul(sayfa) or asin
    onceden = con.execute("SELECT 1 FROM taranan WHERE asin=?", (parent,)).fetchone() is not None

    if parent != asin and yakin_zamanda_tarandi(con, parent, gun):
        taranma_kaydi(con, asin, takip["id"], False)
        return
    if not marka_uygun(b["marka"], takip):
        taranma_kaydi(con, asin, takip["id"], False)
        taranma_kaydi(con, parent, takip["id"], False)
        return

    varyantlar = varyantlari_cikar(sayfa)
    if not varyantlar:
        varyantlar = {v["asin"]: [v["etiket"]] for v in tr.page.evaluate(VARYANT_JS)}
    eslesen = {a: " ".join(d) for a, d in varyantlar.items() if varyant_uyar(d, kural)}
    kaynak = ""
    if not varyantlar:
        # Tek bedenli ilan: beden yalnızca başlıkta yazıyor olabilir ("... W34 x L34")
        etiket = basliktan_beden(b["baslik"], kural)
        if etiket:
            eslesen = {asin: f"{etiket} (başlıktan)"}
            kaynak = " (başlıktan)"
    log(f"     {len(varyantlar)} varyant, aranan beden: {len(eslesen)}{kaynak}")
    taranma_kaydi(con, asin, takip["id"], bool(eslesen))
    taranma_kaydi(con, parent, takip["id"], bool(eslesen))
    # Aynı ürünün diğer renk/beden ilanları da tarandı sayılsın; kuyruktaysa ayrıca açılmasın
    for kardes in varyantlar:
        if kardes not in (asin, parent):
            taranma_kaydi(con, kardes, takip["id"], kardes in eslesen)
    con.commit()

    for cocuk, etiket in eslesen.items():
        if con.execute("SELECT 1 FROM urunler WHERE asin=?", (cocuk,)).fetchone():
            continue
        cb = b if cocuk == asin else urun_sayfasi(tr, cocuk)
        if not cb:
            continue
        if not marka_uygun(cb["marka"], takip) or not baslik_uygun(cb["baslik"], takip):
            continue
        beden_ok, neden = beden_dogrula(cocuk, cb, kural)
        fiyat, stokta = cb["fiyat"], cb["stokta"]
        if not beden_ok:
            if cb.get("sayfa_asin") == cocuk:
                log(f"     {cocuk} atlandı ({neden})")
                continue
            log(f"     {cocuk} sayfada doğrulanamadı ({neden}), stok yok sayıldı")
            fiyat, stokta = None, False
        kaydet(con, takip, ayarlar, olaylar, asin=cocuk, parent=parent, baslik=cb["baslik"],
               beden=etiket, fiyat=fiyat, liste=cb["liste"], stokta=stokta,
               yeni_beden=onceden)


# ---------------------------------------------------------------- ayarlar

def ayarlari_yukle() -> dict:
    import yaml
    with CONFIG_PATH.open(encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    a = cfg.setdefault("ayarlar", {}) or {}
    cfg["ayarlar"] = a
    a.setdefault("min_indirim_yuzde", 5)
    a.setdefault("yeni_urun_bildir", False)
    return cfg
